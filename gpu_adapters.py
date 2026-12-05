"""Read physical GPU identities and memory capacities from DXGI, and whether each GPU is integrated from DXCore.

Integrated or discrete is Windows' own answer (DXCore's IsIntegrated adapter property), never guessed from memory
size: an integrated GPU can have a large UMA carve-out. When DXCore can't answer (older Windows, a LUID it doesn't
know), "integrated" is None (unknown) unless another LUID of the same hardware has an answer."""

import ctypes
from ctypes import wintypes
from uuid import UUID


class AdapterDescription(ctypes.Structure):
    _fields_ = [
        ("name", wintypes.WCHAR * 128),
        ("vendor", wintypes.UINT),
        ("device", wintypes.UINT),
        ("subsystem", wintypes.UINT),
        ("revision", wintypes.UINT),
        ("dedicated_video", ctypes.c_size_t),
        ("dedicated_system", ctypes.c_size_t),
        ("shared_system", ctypes.c_size_t),
        ("luid_low", wintypes.DWORD),
        ("luid_high", wintypes.LONG),
        ("flags", wintypes.UINT),
    ]


def method(instance, slot, result, *arguments):
    vtable = ctypes.cast(instance, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    return ctypes.WINFUNCTYPE(result, ctypes.c_void_p, *arguments)(vtable[slot])


class Luid(ctypes.Structure):
    _fields_ = [("low", wintypes.DWORD), ("high", wintypes.LONG)]


IID_DXCORE_ADAPTER_FACTORY = "78ee5945-c36e-4b13-a669-005dd11c0f06"
IID_DXCORE_ADAPTER = "f0db4c7f-fe5a-42a2-bd62-f2a6cf6fc83e"
DXCORE_IS_INTEGRATED = 12  # DXCoreAdapterProperty::IsIntegrated (a bool)


def _guid(text):
    return ctypes.create_string_buffer(UUID(text).bytes_le)


def integrated_by_luid(luids):
    """{luid: True / False} from DXCore for the LUIDs it knows; {} if DXCore is unavailable."""
    try:
        dxcore = ctypes.WinDLL("dxcore")
    except OSError:
        return {}
    create = dxcore.DXCoreCreateAdapterFactory
    create.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    create.restype = wintypes.LONG
    factory = ctypes.c_void_p()
    if create(_guid(IID_DXCORE_ADAPTER_FACTORY), ctypes.byref(factory)) < 0 or not factory:
        return {}
    found = {}
    try:
        # IDXCoreAdapterFactory::GetAdapterByLuid is slot 4; IDXCoreAdapter::IsPropertySupported 5, GetProperty 6.
        by_luid = method(factory, 4, wintypes.LONG, ctypes.POINTER(Luid), ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
        for high, low in luids:
            adapter = ctypes.c_void_p()
            luid = Luid(low, high - (1 << 32) if high >= 1 << 31 else high)
            if by_luid(factory, ctypes.byref(luid), _guid(IID_DXCORE_ADAPTER), ctypes.byref(adapter)) < 0 or not adapter:
                continue  # DXGI lists some GPUs under extra LUIDs that DXCore doesn't know
            try:
                if not method(adapter, 5, ctypes.c_bool, ctypes.c_int)(adapter, DXCORE_IS_INTEGRATED):
                    continue
                value = ctypes.c_bool()
                get = method(adapter, 6, wintypes.LONG, ctypes.c_int, ctypes.c_size_t, ctypes.c_void_p)
                if get(adapter, DXCORE_IS_INTEGRATED, ctypes.sizeof(value), ctypes.byref(value)) >= 0:
                    found[high, low] = bool(value.value)
            finally:
                method(adapter, 2, wintypes.ULONG)(adapter)
    finally:
        method(factory, 2, wintypes.ULONG)(factory)
    return found


def with_integrated(adapters, known):
    """Each adapter with "integrated": DXCore's answer for its LUID, else a sibling's with the same hardware id, else
    None (unknown). Pure: tested."""
    by_hardware = {}
    for adapter in adapters:
        if adapter["luid"] in known:
            by_hardware.setdefault(adapter["hardware"], known[adapter["luid"]])
    return [dict(adapter, integrated=known.get(adapter["luid"], by_hardware.get(adapter["hardware"])))
            for adapter in adapters]


def enumerate_adapters():
    dxgi = ctypes.WinDLL("dxgi")
    create = dxgi.CreateDXGIFactory1
    create.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    create.restype = wintypes.LONG
    iid = ctypes.create_string_buffer(UUID("770aae78-f26f-4dba-a829-253c83d1b387").bytes_le)
    factory = ctypes.c_void_p()
    if create(iid, ctypes.byref(factory)) < 0:
        raise RuntimeError("DXGI could not open the GPU factory")
    adapters = []
    try:
        get_adapter = method(factory, 12, wintypes.LONG, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p))
        index = 0
        while True:
            adapter = ctypes.c_void_p()
            result = get_adapter(factory, index, ctypes.byref(adapter))
            if result & 0xFFFFFFFF == 0x887A0002:
                break
            if result < 0:
                raise RuntimeError(f"DXGI could not enumerate GPU {index}")
            index += 1
            try:
                desc = AdapterDescription()
                get_desc = method(adapter, 10, wintypes.LONG, ctypes.POINTER(AdapterDescription))
                if get_desc(adapter, ctypes.byref(desc)) < 0:
                    raise RuntimeError("DXGI could not read a GPU description")
                if desc.flags & 2:
                    continue
                adapters.append({
                    "name": desc.name,
                    "hardware": (desc.vendor, desc.device, desc.subsystem),
                    "luid": (desc.luid_high & 0xFFFFFFFF, desc.luid_low),
                    "dedicated_max": desc.dedicated_video,
                    "shared_max": desc.shared_system,
                })
            finally:
                method(adapter, 2, wintypes.ULONG)(adapter)
    finally:
        method(factory, 2, wintypes.ULONG)(factory)
    try:
        known = integrated_by_luid([adapter["luid"] for adapter in adapters])
    except (OSError, AttributeError):  # no DXCore entry point: the type stays unknown
        known = {}
    return with_integrated(adapters, known)
