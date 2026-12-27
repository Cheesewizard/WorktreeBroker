"""Sample per-GPU activity from Windows' GPU Engine PDH counter."""

import re

_INSTANCE = re.compile(
    r"pid_(?P<pid>\d+)_luid_0x(?P<high>[0-9a-f]+)_0x(?P<low>[0-9a-f]+)"
    r"_phys_(?P<phys>\d+)_eng_(?P<engine>\d+)(?:_|$)", re.IGNORECASE)


def aggregate_gpu_activity(instances, engine_values=None):
    """Return the busiest engine utilization for each GPU."""
    engines = {}
    names = {}
    for instance, value in instances.items():
        match = _INSTANCE.search(str(instance))
        if match is None:
            continue
        try:
            percent = float(value)
        except (TypeError, ValueError):
            continue
        if percent < 0:
            continue
        identity = (int(match["high"], 16), int(match["low"], 16),
                    int(match["phys"]), int(match["engine"]))
        if identity not in names:
            names[identity] = instance.partition("_engtype_")[2] or "Engine"
        engines[identity] = engines.get(identity, 0.0) + percent

    by_gpu = {}
    for identity, percent in engines.items():
        high, low, physical, engine = identity
        luid = high, low
        if engine_values is not None:
            label = f"{names[identity]}  ·  {physical}:{engine}"
            engine_values[luid, label] = min(100.0, percent)
        by_gpu[luid] = max(by_gpu.get(luid, 0.0), min(100.0, percent))
    return by_gpu


class GpuActivity:
    """A reusable GPU activity sampler owned by one caller thread."""

    def __init__(self):
        self.engine_values = {}
        self._closed = False
        self._query = None
        self._counter = None

    def sample(self):
        self.engine_values.clear()
        if self._closed:
            raise RuntimeError("GPU activity sampler is closed")
        try:
            import win32pdh as pdh
        except ImportError as error:
            raise RuntimeError("Windows GPU activity requires pywin32") from error

        query = self._query
        priming = query is None
        if priming:
            query = pdh.OpenQuery()
            try:
                path = pdh.MakeCounterPath((None, "GPU Engine", "*", None, -1,
                                            "Utilization Percentage"))
                self._counter = pdh.AddCounter(query, path)
            except pdh.error:
                pdh.CloseQuery(query)
                raise
            self._query = query

        try:
            pdh.CollectQueryData(query)
            if priming:
                return {}
            instances = pdh.GetFormattedCounterArray(self._counter, pdh.PDH_FMT_DOUBLE)
        except pdh.error:
            self._close_query()
            raise
        return aggregate_gpu_activity(instances, self.engine_values)

    def close(self):
        self._closed = True
        self._close_query()

    def _close_query(self):
        if self._query is None:
            return
        import win32pdh as pdh

        try:
            pdh.CloseQuery(self._query)
        finally:
            self._query = None
            self._counter = None
