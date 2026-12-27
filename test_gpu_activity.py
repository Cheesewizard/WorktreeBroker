"""GPU activity sampler tests, including pure aggregation and PDH recovery."""

import sys
import types

import pytest

from gpu_activity import GpuActivity, aggregate_gpu_activity


def instance(luid=(1, 2), phys=0, engine=0, pid=1):
    return f"pid_{pid}_luid_0x{luid[0]:x}_0x{luid[1]:x}_phys_{phys}_eng_{engine}_engtype_3D"


def test_aggregation_sums_pid_shares_and_uses_busiest_engine():
    values = {
        instance(engine=0, pid=10): 20,
        instance(engine=0, pid=11): 65,
        instance(engine=1, pid=12): 80,
        instance(luid=(3, 4), engine=0): 4,
    }

    engines = {}
    assert aggregate_gpu_activity(values, engines) == {(1, 2): 85.0, (3, 4): 4.0}
    assert engines == {((1, 2), "3D  ·  0:0"): 85, ((1, 2), "3D  ·  0:1"): 80, ((3, 4), "3D  ·  0:0"): 4}


def test_aggregation_omits_missing_and_unrecognised_instances():
    assert aggregate_gpu_activity({"_Total": 100, instance(): 0}) == {(1, 2): 0.0}
    assert aggregate_gpu_activity({"_Total": 100, "not-an-instance": 50}) == {}


def test_sampler_reopens_query_after_collection_failure(monkeypatch):
    queries = []
    closed = []
    collections = iter([RuntimeError("broken"), None, None])

    class PdhError(Exception):
        pass

    def open_query():
        query = len(queries) + 1
        queries.append(query)
        return query

    def collect(query):
        error = next(collections)
        if error:
            raise PdhError(str(error))

    fake = types.SimpleNamespace(
        error=PdhError,
        PDH_FMT_DOUBLE=1,
        OpenQuery=open_query,
        MakeCounterPath=lambda path: path,
        AddCounter=lambda query, path: (query, path),
        CollectQueryData=collect,
        GetFormattedCounterArray=lambda counter, fmt: {instance(): 12.5},
        CloseQuery=lambda query: closed.append(query),
    )
    monkeypatch.setitem(sys.modules, "win32pdh", fake)

    sampler = GpuActivity()
    try:
        with pytest.raises(PdhError):
            sampler.sample()
        assert sampler.sample() == {}
        assert sampler.sample() == {(1, 2): 12.5}
    finally:
        sampler.close()
    assert closed == [1, 2]


def test_sampler_primes_and_recovers_from_format_error(monkeypatch):
    class PdhWarmupError(Exception):
        pass

    reads = iter([PdhWarmupError("not ready"), {instance(): 7.5}])

    def formatted(_counter, _format):
        value = next(reads)
        if isinstance(value, Exception):
            raise value
        return value

    fake = types.SimpleNamespace(
        error=PdhWarmupError,
        PDH_FMT_DOUBLE=1,
        OpenQuery=lambda: 1,
        MakeCounterPath=lambda path: path,
        AddCounter=lambda query, path: (query, path),
        CollectQueryData=lambda query: None,
        GetFormattedCounterArray=formatted,
        CloseQuery=lambda query: None,
    )
    monkeypatch.setitem(sys.modules, "win32pdh", fake)

    sampler = GpuActivity()
    try:
        assert sampler.sample() == {}
        with pytest.raises(PdhWarmupError):
            sampler.sample()
        assert sampler.sample() == {}
        assert sampler.sample() == {(1, 2): 7.5}
    finally:
        sampler.close()
