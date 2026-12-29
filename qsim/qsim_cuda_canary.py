"""Private exact-image qsim qualification. Never imported by the service API."""
import argparse
import ctypes
import hashlib
import json
from pathlib import Path
import random
import resource
import sys

from .worker import remote, simulate_qsim

GIB = 1024**3
VRAM_TRACE_LIBRARY = "/opt/qsim/vram/wqs_vram.so"
CASES = {"bit-order": (8, 0), "24q": (24, 20), "26q": (26, 60)}


def fixture(case):
    """Use the discovery matrix's first seed and a common QASM 2 dialect."""
    width, depth = CASES[case]
    rng = random.Random(481516 + width + depth)
    program = [f'OPENQASM 2.0; include "qelib1.inc"; qreg q[{width}];']
    if not depth:
        program.extend(("x q[0];", "x q[3];"))
    for layer in range(depth):
        for qubit in range(width):
            gate = ("rx", "ry", "rz")[(layer + qubit) % 3]
            angle = rng.uniform(-2.8, 2.8)
            program.append(f"{gate}({angle:.14g}) q[{qubit}];")
        for qubit in range(layer % 2, width - 1, 2):
            program.append(f"cx q[{qubit}],q[{qubit + 1}];")
    indices = [0, (1 << width) - 1, (1 << (width - 1)) | (1 << (width - 4))]
    while len(indices) < 64:
        value = rng.randrange(1 << width)
        if value not in indices:
            indices.append(value)
    order = "big" if depth else "little"
    bitstrings = [format(index, f"0{width}b") for index in indices]
    if order == "little":
        bitstrings = [bits[::-1] for bits in bitstrings]
    return {
        "engine": "qsim", "input_format": "qasm2", "operation": "basis_probabilities",
        "circuit": "".join(program), "bit_order": order, "bitstrings": bitstrings,
    }


def verify_fixture(request):
    keys = ("engine", "input_format", "operation", "circuit", "bit_order", "bitstrings")
    selected = {key: request.get(key) for key in keys}
    if (any(selected == fixture(case) for case in CASES)
            and not request.get("bindings", {})
            and set(request) <= set(keys) | {"name", "shots", "seed", "bindings"}):
        return
    raise ValueError("The canary requires one of its frozen probability fixtures")


class AllocationEvent(ctypes.Structure):
    _fields_ = [
        ("timestamp", ctypes.c_uint64), ("address", ctypes.c_uint64), ("bytes", ctypes.c_uint64),
        ("context", ctypes.c_uint32), ("is_release", ctypes.c_uint32),
    ]


def peak_allocated_bytes(events):
    active = {}
    current = peak = 0
    for event in sorted(events, key=lambda event: event.timestamp):
        if not event.timestamp:
            return None
        key = (event.context, event.address)
        if event.is_release:
            if key not in active:
                return None
            current -= active.pop(key)
        else:
            if key in active or not event.bytes:
                return None
            active[key] = event.bytes
            current += event.bytes
            peak = max(peak, current)
    return peak or None


def start_vram_trace():
    try:
        trace = ctypes.CDLL(VRAM_TRACE_LIBRARY)
    except OSError:
        return None
    trace.wqs_vram_start.argtypes = []
    trace.wqs_vram_start.restype = ctypes.c_int
    return trace if trace.wqs_vram_start() else None


def finish_vram_trace(trace):
    if trace is None:
        return None
    events = ctypes.POINTER(AllocationEvent)()
    trace.wqs_vram_finish.argtypes = [ctypes.POINTER(ctypes.POINTER(AllocationEvent))]
    trace.wqs_vram_finish.restype = ctypes.c_int
    count = trace.wqs_vram_finish(ctypes.byref(events))
    return peak_allocated_bytes(events[:count]) if count > 0 else None


def simulate(source, output, arm, *, measure_vram=False):
    gpu = arm == "cuda"
    request = json.loads(source.read_text())
    verify_fixture(request)
    if not gpu:
        limit = 3 * GIB
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    resource.setrlimit(resource.RLIMIT_FSIZE, (12 * 1024**2,) * 2)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    proof = {}

    def simulator_factory(qsimcirq):
        simulator = qsimcirq.QSimSimulator(qsim_options=qsimcirq.QSimOptions(
            cpu_threads=1 if gpu else 2, use_gpu=gpu, gpu_mode=0,
            **({"max_fused_gate_size": 4} if gpu else {}),
        ))
        native = simulator._sim_module
        if gpu and native.__name__ != "qsimcirq.qsim_cuda":
            raise RuntimeError("qsim CUDA module was not selected")
        if not gpu and native.__name__ in ("qsimcirq.qsim_cuda", "qsimcirq.qsim_custatevec"):
            raise RuntimeError("CPU comparison selected a GPU module")
        proof["native_module"] = native.__name__
        proof["native_sha256"] = hashlib.sha256(Path(native.__file__).read_bytes()).hexdigest()
        return simulator

    trace = start_vram_trace() if gpu and measure_vram else None
    try:
        simulate_qsim(request, output, simulator_factory=simulator_factory)
    finally:
        if gpu and measure_vram:
            proof["peak_cuda_allocated_bytes"] = finish_vram_trace(trace)
    proof["rss_peak_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    response = json.loads(output.read_text())
    response["summary"]["canary_native"] = proof
    output.write_text(json.dumps(response, allow_nan=False))
    print(json.dumps(proof, sort_keys=True), flush=True)


def main():
    if sys.argv[1:] == ["--remote"]:
        raise SystemExit(remote(
            simulator_module="qsim.qsim_cuda_canary", simulator_args=("cuda",),
            device_env=("CUDA_VISIBLE_DEVICES", "LD_LIBRARY_PATH"),
        ))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("arm", choices=("cpu", "cuda"))
    parser.add_argument("source", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--measure-vram", action="store_true")
    args = parser.parse_args()
    simulate(args.source, args.output, args.arm, measure_vram=args.measure_vram)


if __name__ == "__main__":
    main()
