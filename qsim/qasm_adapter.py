"""Pinned native QASM import inside the credential-free simulation child."""

# New operations admitted only after their worker contract is verified.
SUPPORTED_COMBINATIONS = {
    "qsim": {"qasm2": ("sample",), "qasm3": ("sample", "basis_probabilities")},
    "aer": {"qasm2": ("sample",), "qasm3": ("sample",)},
}


def _preflight(source, shots, *, max_qubits=26, max_circuit_chars=65536):
    import math
    from cirq.contrib.qasm_import._lexer import QasmLexer

    if type(max_qubits) is not int or not 1 <= max_qubits <= 30:
        raise ValueError('resource_limit: qubit limit')
    if type(max_circuit_chars) is not int or not 1 <= max_circuit_chars <= 131072:
        raise ValueError('resource_limit: circuit size')
    if not isinstance(source, str) or len(source) > max_circuit_chars:
        raise ValueError('resource_limit: circuit size')
    lexer = QasmLexer()
    lexer.input(source)
    tokens = list(iter(lexer.token, None))
    quantum = classical = 0
    for i, token in enumerate(tokens):
        if token.type in ('IF', '^'):
            raise ValueError('unsupported_feature: conditions or exponent expressions')
        if token.type in ('QELIBINC', 'STDGATESINC'):
            name = token.value.split('"')[1]
            if name not in ('qelib1.inc', 'stdgates.inc'):
                raise ValueError('unsupported_feature: include name')
        if token.type in ('NUMBER', 'NATURAL_NUMBER'):
            if not math.isfinite(token.value) or abs(token.value) > 1e100:
                raise ValueError('invalid_circuit: numeric literal')
        if token.type not in ('QREG', 'CREG', 'QUBIT', 'BIT'):
            continue
        tail = tokens[i + 1:i + 6]
        if token.type in ('QREG', 'CREG'):
            if [t.type for t in tail] != ['ID', '[', 'NATURAL_NUMBER', ']', ';']:
                raise ValueError('invalid_circuit: register declaration')
            size = tail[2].value
        elif len(tail) >= 2 and [t.type for t in tail[:2]] == ['ID', ';']:
            size = 1
        elif [t.type for t in tail] == ['[', 'NATURAL_NUMBER', ']', 'ID', ';']:
            size = tail[1].value
        else:
            raise ValueError('invalid_circuit: register declaration')
        if size < 1:
            raise ValueError('invalid_circuit: empty register')
        if token.type in ('QREG', 'QUBIT'):
            quantum += size
        else:
            classical += size
        if quantum > max_qubits or classical * shots > 1_000_000:
            raise ValueError('resource_limit: register allocation')
    if not 1 <= quantum <= max_qubits:
        raise ValueError('resource_limit: declared qubits')
    return quantum, classical


def _check_expansion(circuit, cache=None, depth=0, validate=False):
    import cirq
    import numpy as np
    from qsimcirq.qsim_circuit import _has_cirq_gate_kind

    if depth > 32:
        raise ValueError('resource_limit: gate nesting')
    cache = {} if cache is None else cache
    if id(circuit) in cache:
        count, height = cache[id(circuit)]
        if depth + height > 32:
            raise ValueError('resource_limit: gate nesting')
        return count, height
    count = height = 0
    for op in circuit.all_operations():
        if isinstance(op, cirq.CircuitOperation):
            if op.repetitions != 1:
                raise ValueError('unsupported_feature: gate repetitions')
            child_count, child_height = _check_expansion(op.circuit, cache, depth + 1, validate)
            count += child_count
            height = max(height, child_height + 1)
        else:
            if isinstance(op, cirq.ClassicallyControlledOperation):
                raise ValueError('unsupported_feature: classical conditions')
            if len(op.qubits) > 5:
                raise ValueError('unsupported_feature: gate width')
            if validate and cirq.is_parameterized(op):
                raise ValueError('invalid_binding: unresolved parameter')
            # Builtin decompositions are bounded independently of custom graphs.
            if isinstance(op.gate, (cirq.MeasurementGate, cirq.ResetChannel)):
                count += 1
            else:
                if validate:
                    matrix = cirq.unitary(op, default=None)
                    if matrix is None or not np.all(np.isfinite(matrix)):
                        raise ValueError('invalid_circuit: nonfinite or unsupported gate')
                count += len(cirq.decompose(op, keep=_has_cirq_gate_kind))
        if count > 65536:
            raise ValueError('resource_limit: expanded operations')
    cache[id(circuit)] = count, height
    return count, height


def prepare(request, *, max_qubits=26, max_circuit_chars=65536):
    """Return the native circuit and explicit register metadata, without execution."""
    import importlib.metadata
    import math
    import numpy as np
    import cirq
    from cirq.contrib.qasm_import._parser import QasmParser

    try:
        with np.errstate(all="raise"):
            if request.get('engine') != 'qsim' or request.get('input_format') not in ('qasm2', 'qasm3'):
                raise ValueError('unsupported_feature: engine or input format')
            operation = request.get('operation', 'basis_probabilities')
            # Probability queries allocate no per-shot classical memory. Keep the
            # single-register allocation bound, without multiplying by API defaults.
            shots = request.get('shots', 1) if operation == 'sample' else 1
            if type(shots) is not int or not 1 <= shots <= 10000:
                raise ValueError('resource_limit: shots')
            if (
                type(max_qubits) is int
                and max_qubits == 26
                and type(max_circuit_chars) is int
                and max_circuit_chars == 65536
            ):
                quantum, classical = _preflight(request['circuit'], shots)
            else:
                quantum, classical = _preflight(
                    request['circuit'],
                    shots,
                    max_qubits=max_qubits,
                    max_circuit_chars=max_circuit_chars,
                )
            parsed = QasmParser().parse(request['circuit'])
            from cirq.contrib.qasm_import._lexer import QasmLexer
            lexer = QasmLexer()
            lexer.input(request['circuit'])
            first = lexer.token()
            expected = '2.0' if request['input_format'] == 'qasm2' else '3.0'
            if first is None or first.type != 'FORMAT_SPEC' or first.value != expected:
                raise ValueError('invalid_circuit: format mismatch')
            bindings = request.get('bindings', {})
            if request['input_format'] == 'qasm2' and (parsed.input_params or bindings):
                raise ValueError('unsupported_feature: parameter bindings')
            if any(kind not in ('float[32]', 'float[64]', 'angle[32]', 'angle[64]')
                   for kind in parsed.input_params.values()):
                raise ValueError('unsupported_feature: input type')
            if not isinstance(bindings, dict) or set(bindings) != set(parsed.input_params):
                raise ValueError('invalid_binding: declared parameter names')
            if any(type(value) not in (int, float) or not math.isfinite(value)
                   for value in bindings.values()):
                raise ValueError('invalid_binding: finite numeric values required')
            _check_expansion(parsed.circuit)
            # Native expansion applies each call's own qubit and parameter maps.
            # The compact graph budget must pass before any resolving or unrolling.
            circuit = cirq.unroll_circuit_op(parsed.circuit, deep=True, tags_to_check=None)
            circuit = cirq.resolve_parameters(circuit, {key: float(value) for key, value in bindings.items()})
            _check_expansion(circuit, validate=True)
            qubits = [cirq.NamedQubit(f'{name}_{i}') for name, size in parsed.qregs.items() for i in range(size)]
            registers, offset = [], 0
            for name, size in parsed.cregs.items():
                registers.append(dict(name=name, size=size, offset=offset))
                offset += size
            if len(qubits) != quantum or offset != classical:
                raise ValueError('invalid_circuit: register metadata')
            events = {}
            nonunitary = False
            for op in circuit.all_operations():
                if cirq.is_measurement(op):
                    key = cirq.measurement_key_name(op)
                    events[key] = events.get(key, 0) + 1
                if not cirq.has_unitary(op):
                    nonunitary = True
            if (classical + sum(events.values())) * shots > 1_000_000:
                raise ValueError('resource_limit: classical memory and measurement records')
            if operation == 'basis_probabilities' and nonunitary:
                raise ValueError('unsupported_feature: nonunitary probabilities')
            if operation == 'sample' and not events:
                raise ValueError('invalid_circuit: sampling requires measurement')
            if operation not in ('sample', 'basis_probabilities'):
                raise ValueError('unsupported_feature: operation')
            return circuit, dict(registers=registers, qubits=qubits, events=events,
                classical_bits=classical, input_format=request['input_format'],
                custom_gates=any(isinstance(op, cirq.CircuitOperation) for op in parsed.circuit.all_operations()),
                engine_version=importlib.metadata.version('qsimcirq'),
                importer_version=importlib.metadata.version('cirq-core'))
    except Exception as error:
        message = str(error)
        if isinstance(error, ValueError) and message.startswith((
                'resource_limit:', 'unsupported_feature:', 'invalid_circuit:', 'invalid_binding:')):
            raise ValueError(message) from None
        raise ValueError('invalid_circuit: unsupported or malformed QASM') from None


def final_memory(native_result, metadata, shots):
    """Map native measurement events to complete final classical memory."""
    import numpy as np

    memory = np.zeros((shots, metadata['classical_bits']), dtype=np.uint8)
    records = native_result.records
    if set(records) != set(metadata['events']):
        raise ValueError('execution_failed: measurement record keys')
    for register in metadata['registers']:
        for index in range(register['size']):
            key = f"{register['name']}_{index}"
            if key not in records:
                continue
            values = np.asarray(records[key])
            if values.shape != (shots, metadata['events'][key], 1) or not np.all((values == 0) | (values == 1)):
                raise ValueError('execution_failed: incomplete measurement records')
            memory[:, register['offset'] + index] = values[:, -1, 0]
    return memory
