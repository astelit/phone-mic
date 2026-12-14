"""A tiny TensorFlow Lite interpreter in numpy.

Reads a .tflite file (a FlatBuffer, see tensorflow/lite/schema/schema.fbs)
and runs float32 models made of a small set of operators. It exists so the
DTLN-aec echo-cancelling network can run without TensorFlow or any other
native library, which Windows Smart App Control would block.
"""
import struct
import time

import numpy as np

# BuiltinOperator codes used by the supported operators.
OPS = {0: "ADD", 2: "CONCATENATION", 3: "CONV_2D", 9: "FULLY_CONNECTED", 14: "LOGISTIC",
       18: "MUL", 22: "RESHAPE", 28: "TANH", 39: "TRANSPOSE", 40: "MEAN", 41: "SUB",
       42: "DIV", 43: "SQUEEZE", 45: "STRIDED_SLICE", 49: "SPLIT", 55: "MAXIMUM",
       57: "MINIMUM", 75: "SQRT", 76: "RSQRT", 78: "POW", 83: "PACK", 88: "UNPACK",
       99: "SQUARED_DIFFERENCE", 102: "SPLIT_V", 19: "RELU", 74: "SUM", 73: "LOG",
       47: "EXP", 101: "ABS", 36: "GATHER", 44: "UNIDIRECTIONAL_SEQUENCE_LSTM",
       6: "DEQUANTIZE", 34: "PAD", 114: "QUANTIZE", 127: "BATCH_MATMUL", 32: "CUSTOM",
       92: "SQUARE"}

# TensorType -> numpy dtype
DTYPES = {0: np.float32, 1: np.float16, 2: np.int32, 3: np.uint8, 4: np.int64, 6: np.bool_,
          9: np.int8, 7: np.int16}


class _Table:
    """Read access to one FlatBuffer table."""

    def __init__(self, buf, pos):
        self.buf, self.pos = buf, pos
        vtable = pos - struct.unpack_from("<i", buf, pos)[0]
        self.vsize = struct.unpack_from("<H", buf, vtable)[0]
        self.vtable = vtable

    def _field(self, index):
        entry = 4 + 2 * index
        if entry >= self.vsize:
            return 0
        return struct.unpack_from("<H", self.buf, self.vtable + entry)[0]

    def scalar(self, index, fmt, default=0):
        off = self._field(index)
        return struct.unpack_from("<" + fmt, self.buf, self.pos + off)[0] if off else default

    def _target(self, index):
        off = self._field(index)
        if not off:
            return None
        at = self.pos + off
        return at + struct.unpack_from("<I", self.buf, at)[0]

    def table(self, index):
        at = self._target(index)
        return _Table(self.buf, at) if at is not None else None

    def vector(self, index):
        """(start, length) of a vector field, or None."""
        at = self._target(index)
        if at is None:
            return None
        return at + 4, struct.unpack_from("<I", self.buf, at)[0]

    def ints(self, index, fmt="i"):
        vec = self.vector(index)
        if vec is None:
            return []
        start, n = vec
        return list(struct.unpack_from(f"<{n}{fmt}", self.buf, start))

    def tables(self, index):
        vec = self.vector(index)
        if vec is None:
            return []
        start, n = vec
        out = []
        for i in range(n):
            at = start + 4 * i
            out.append(_Table(self.buf, at + struct.unpack_from("<I", self.buf, at)[0]))
        return out

    def string(self, index):
        vec = self.vector(index)
        if vec is None:
            return ""
        start, n = vec
        return self.buf[start:start + n].decode("utf-8", "replace")

    def bytes(self, index):
        vec = self.vector(index)
        if vec is None:
            return b""
        start, n = vec
        return self.buf[start:start + n]


def _act(x, code):
    if code == 1:
        return np.maximum(x, 0)                    # RELU
    if code == 3:
        return np.clip(x, 0, 6)                    # RELU6
    if code == 4:
        return np.tanh(x)
    if code == 2:
        return np.clip(x, -1, 1)                   # RELU_N1_TO_1
    return x


def _sigmoid(x):
    return 0.5 * (np.tanh(0.5 * x) + 1.0)


class Interpreter:
    """Loads a float32 .tflite model; call run({input_index: array}) per step."""

    def __init__(self, path):
        with open(path, "rb") as f:
            buf = f.read()
        model = _Table(buf, struct.unpack_from("<I", buf, 0)[0])
        codes = []
        for oc in model.tables(1):
            code = oc.scalar(3, "i", 0)
            deprecated = oc.scalar(0, "b", 0)
            codes.append(max(code, deprecated))
        buffers = [b.bytes(0) for b in model.tables(4)]
        graph = model.tables(2)[0]

        self.tensors = []          # (name, shape, dtype)
        self.values = {}           # constant tensors
        for i, t in enumerate(graph.tables(0)):
            shape = t.ints(0)
            dtype = DTYPES.get(t.scalar(1, "b", 0), np.float32)
            name = t.string(3)
            self.tensors.append((name, shape, dtype))
            data = buffers[t.scalar(2, "I", 0)] if t.scalar(2, "I", 0) < len(buffers) else b""
            if data:
                value = np.frombuffer(data, dtype=dtype).reshape(shape) if shape else \
                    np.frombuffer(data, dtype=dtype)[0]
                if dtype == np.float16:
                    value = value.astype(np.float32)
                self.values[i] = value
        self.inputs = graph.ints(1)
        self.outputs = graph.ints(2)

        self.ops = []
        for op in graph.tables(3):
            code = codes[op.scalar(0, "I", 0)]
            name = OPS.get(code, f"op{code}")
            options = op.table(4)
            self.ops.append((name, op.ints(1), op.ints(2), options))
        self._prepare()

    # -------------------------------------------------------------- options

    def _prepare(self):
        """Decode each operator's options once, and pre-transpose weights."""
        prepared = []
        for name, ins, outs, opt in self.ops:
            o = {}
            if name == "FULLY_CONNECTED":
                o["act"] = opt.scalar(0, "b", 0) if opt else 0
                o["keep"] = bool(opt.scalar(2, "b", 0)) if opt else False
                w = self.values.get(ins[1])
                if w is not None:
                    o["wt"] = np.ascontiguousarray(w.T)
            elif name in ("ADD", "MUL", "SUB", "DIV"):
                o["act"] = opt.scalar(0, "b", 0) if opt else 0
            elif name == "CONCATENATION":
                o["axis"] = opt.scalar(0, "i", 0)
                o["act"] = opt.scalar(1, "b", 0)
            elif name == "RESHAPE":
                o["shape"] = opt.ints(0) if opt else None
            elif name == "STRIDED_SLICE":
                o.update(begin=opt.scalar(0, "i", 0), end=opt.scalar(1, "i", 0),
                         ellipsis=opt.scalar(2, "i", 0), new_axis=opt.scalar(3, "i", 0),
                         shrink=opt.scalar(4, "i", 0))
            elif name in ("SPLIT", "SPLIT_V"):
                o["n"] = opt.scalar(0, "i", 0)
            elif name == "CONV_2D":
                o.update(padding=opt.scalar(0, "b", 0), sw=opt.scalar(1, "i", 1),
                         sh=opt.scalar(2, "i", 1), act=opt.scalar(3, "b", 0))
            elif name in ("PACK", "UNPACK"):
                o.update(n=opt.scalar(0, "i", 0), axis=opt.scalar(1, "i", 0))
            elif name in ("MEAN", "SUM"):
                o["keep"] = bool(opt.scalar(0, "b", 0)) if opt else False
            elif name == "SQUEEZE":
                o["dims"] = opt.ints(0) if opt else []
            prepared.append((name, ins, outs, o))
        self.ops = prepared

    def check(self):
        """Names of operators this interpreter cannot run (empty when fine)."""
        known = {"ADD", "CONCATENATION", "CONV_2D", "FULLY_CONNECTED", "LOGISTIC", "MUL",
                 "RESHAPE", "TANH", "TRANSPOSE", "MEAN", "SUB", "DIV", "SQUEEZE",
                 "STRIDED_SLICE", "SPLIT", "SPLIT_V", "MAXIMUM", "MINIMUM", "SQRT", "RSQRT",
                 "POW", "PACK", "UNPACK", "SQUARED_DIFFERENCE", "RELU", "SUM", "LOG", "EXP",
                 "ABS", "DEQUANTIZE", "SQUARE"}
        return sorted({op[0] for op in self.ops} - known)

    # ------------------------------------------------------------------ run

    def run(self, feeds):
        """feeds: {input position (0, 1, ...): array}. Returns the outputs in order."""
        v = dict(self.values)
        for position, array in feeds.items():
            v[self.inputs[position]] = np.asarray(array, np.float32)
        timing = getattr(self, "timing", None)
        for name, ins, outs, o in self.ops:
            if timing is not None:
                started = time.perf_counter()
            x = [v[i] if i >= 0 else None for i in ins]
            if name == "FULLY_CONNECTED":
                a = x[0].astype(np.float32, copy=False)     # float64 would copy the weights
                y = a.reshape(-1, a.shape[-1]) @ (o["wt"] if "wt" in o else x[1].T)
                if len(x) > 2 and x[2] is not None:
                    y = y + x[2]
                if o["keep"]:
                    y = y.reshape(*a.shape[:-1], y.shape[-1])
                r = _act(y, o["act"])
            elif name == "ADD":
                r = _act(x[0] + x[1], o["act"])
            elif name == "SUB":
                r = _act(x[0] - x[1], o["act"])
            elif name == "MUL":
                r = _act(x[0] * x[1], o["act"])
            elif name == "DIV":
                r = _act(x[0] / x[1], o["act"])
            elif name == "LOGISTIC":
                r = _sigmoid(x[0])
            elif name == "TANH":
                r = np.tanh(x[0])
            elif name == "RELU":
                r = np.maximum(x[0], 0)
            elif name == "CONCATENATION":
                r = _act(np.concatenate(x, axis=o["axis"]), o["act"])
            elif name == "RESHAPE":
                shape = list(x[1]) if len(x) > 1 and x[1] is not None else o["shape"]
                r = x[0].reshape([int(s) for s in shape])
            elif name == "SQUEEZE":
                r = np.squeeze(x[0], axis=tuple(o["dims"])) if o["dims"] else np.squeeze(x[0])
            elif name == "TRANSPOSE":
                r = np.transpose(x[0], [int(p) for p in x[1]])
            elif name == "STRIDED_SLICE":
                r = self._strided_slice(x, o)
            elif name == "SPLIT":
                axis = int(x[0])
                r = np.split(x[1], o["n"], axis=axis)
            elif name == "SPLIT_V":
                sizes = [int(s) for s in x[1]]
                axis = int(x[2])
                r = np.split(x[0], np.cumsum(sizes)[:-1], axis=axis)
            elif name == "PACK":
                r = np.stack(x, axis=o["axis"])
            elif name == "UNPACK":
                r = [np.take(x[0], i, axis=o["axis"]) for i in range(x[0].shape[o["axis"]])]
            elif name in ("MEAN", "SUM"):
                axes = tuple(int(a) for a in np.atleast_1d(x[1]))
                f = np.mean if name == "MEAN" else np.sum
                r = f(x[0], axis=axes, keepdims=o["keep"])
            elif name == "SQUARED_DIFFERENCE":
                r = (x[0] - x[1]) ** 2
            elif name == "SQUARE":
                r = x[0] * x[0]
            elif name == "SQRT":
                r = np.sqrt(x[0])
            elif name == "RSQRT":
                r = 1.0 / np.sqrt(x[0])
            elif name == "POW":
                r = np.power(x[0], x[1])
            elif name == "MAXIMUM":
                r = np.maximum(x[0], x[1])
            elif name == "MINIMUM":
                r = np.minimum(x[0], x[1])
            elif name == "LOG":
                r = np.log(x[0])
            elif name == "EXP":
                r = np.exp(x[0])
            elif name == "ABS":
                r = np.abs(x[0])
            elif name == "DEQUANTIZE":
                r = x[0].astype(np.float32)
            elif name == "CONV_2D":
                r = self._conv2d(x, o)
            else:
                raise NotImplementedError(name)
            if isinstance(r, list):
                for i, value in zip(outs, r):
                    v[i] = value
            else:
                v[outs[0]] = r
            if timing is not None:
                timing[name] = timing.get(name, 0.0) + time.perf_counter() - started
        return [v[i] for i in self.outputs]

    @staticmethod
    def _strided_slice(x, o):
        data = x[0]
        begin, end, strides = (list(np.atleast_1d(a).astype(int)) for a in x[1:4])
        index = []
        for axis in range(len(begin)):
            if o["shrink"] >> axis & 1:
                index.append(begin[axis])
                continue
            b = None if o["begin"] >> axis & 1 else begin[axis]
            e = None if o["end"] >> axis & 1 else end[axis]
            index.append(slice(b, e, strides[axis]))
        return data[tuple(index)]

    @staticmethod
    def _conv2d(x, o):
        # NHWC input, OHWI filter; only what DTLN uses: 1x1 kernels / VALID.
        data, kernel = x[0], x[1]
        out_c, kh, kw, in_c = kernel.shape
        if kh == 1 and kw == 1 and o["sw"] == 1 and o["sh"] == 1:
            y = data @ kernel.reshape(out_c, in_c).T
        else:
            raise NotImplementedError("CONV_2D with kernel > 1")
        if len(x) > 2 and x[2] is not None:
            y = y + x[2]
        return _act(y, o["act"])
