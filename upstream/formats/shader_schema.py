"""Pure-Python parser for Snowdrop textual ``.mshader`` declarations."""

from __future__ import annotations

import re


_SAMPLER_RE = re.compile(
    r"MR_Sampler2D\s+(?P<field>\w+)\s*:\s*MR_Texture(?P<texidx>\d+)\s*"
    r"(?:\{(?P<block>[^{}]*)\}\s*)?"
    r"(?:<(?P<meta>[^<>]*)>\s*)?;",
    re.DOTALL,
)
_TEXTURE_RE = re.compile(r'texture\s*=\s*"([^"]*)"')
_PIN_ID_RE = re.compile(r"pinId\s*=\s*(\d+)")
_LABEL_RE = re.compile(r'label\s*=\s*"([^"]*)"')
_SHADER_TYPE_RE = re.compile(r'shaderType\s*=\s*"([^"]*)"')
_PARAMETER_RE = re.compile(
    r"(?P<type>(?:float|half|int|uint|bool)[1-4]?)\s+"
    r"(?P<field>\w+)\s*<(?P<meta>[^<>]*)>\s*;",
    re.DOTALL,
)
_DEFAULT_RE = re.compile(r"default\s*=\s*([^,>]+)")
_NUMBER_RE = re.compile(
    r"[-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?"
)


def _normalise_path(value):
    return str(value or "").replace("\\", "/").lstrip("/")


def _sampler_role(field):
    key = field.casefold()
    if key in {"color", "decal", "diffuse"}:
        return "d"
    if key == "normal":
        return "n"
    if key == "material":
        return "m"
    if "detailnormal" in key or key == "detailsampler":
        return "detail_normal"
    return key


def parse_shader_source(data):
    """Parse sampler and numeric-parameter metadata from an ``.mshader``."""
    text = data.decode("utf-8", "replace") if isinstance(data, bytes) else str(data)
    shader_type = _SHADER_TYPE_RE.search(text)
    samplers = []
    for match in _SAMPLER_RE.finditer(text):
        block = match.group("block") or ""
        metadata = match.group("meta") or ""
        texture = _TEXTURE_RE.search(block)
        pin_id = _PIN_ID_RE.search(metadata)
        label = _LABEL_RE.search(metadata)
        samplers.append({
            "field": match.group("field"),
            "texture_index": int(match.group("texidx")),
            "role": _sampler_role(match.group("field")),
            "default_texture": _normalise_path(texture.group(1)) if texture else "",
            "pin_id": int(pin_id.group(1)) if pin_id else None,
            "label": label.group(1) if label else "",
            "graph_connectable": pin_id is not None,
        })
    parameters = []
    for match in _PARAMETER_RE.finditer(text):
        metadata = match.group("meta") or ""
        pin_id = _PIN_ID_RE.search(metadata)
        if pin_id is None:
            continue
        label = _LABEL_RE.search(metadata)
        default_match = _DEFAULT_RE.search(metadata)
        default = None
        if default_match:
            raw_default = default_match.group(1).strip()
            lowered = raw_default.casefold()
            if lowered in {"true", "false"}:
                default = lowered == "true"
            else:
                values = [float(value) for value in _NUMBER_RE.findall(raw_default)]
                if values:
                    default = values[0] if len(values) == 1 else values
        parameters.append({
            "field": match.group("field"),
            "value_type": match.group("type"),
            "pin_id": int(pin_id.group(1)),
            "label": label.group(1) if label else "",
            "default": default,
        })
    return {
        "shader_type": shader_type.group(1) if shader_type else "",
        "samplers": samplers,
        "parameters": parameters,
    }


_STATEMENT_RE = re.compile(r"[^;{}]+")
_ASSIGN_RE = re.compile(r"^\s*(?:(?P<type>[A-Za-z_]\w*)\s+)?(?P<name>[A-Za-z_][\w.]*)\s*(?P<op>[-+*/]?=)(?!=)\s*(?P<expr>.+)$", re.DOTALL)
_SAMPLE_CALL_RE = r"MR_Sample\w*\s*\(\s*{field}\s*,"
_OPACITY_TARGET_RE = re.compile(r"(?:^|\.)(opacity|alpha)$", re.IGNORECASE)
_VECTOR4_TYPES = {"float4", "half4", "min16float4", "vec4"}
_CONSTANT_RE = re.compile(r"^(?:float\s*\(\s*)?[-+]?\d+(?:\.\d*)?(?:[eE][-+]?\d+)?f?\s*\)?$")


def _alpha_ref(expr, vector, scalar):
    """Whether `expr` reads the alpha (w/a component) of a vector in `vector`, or names one of `scalar`."""
    for v in vector:
        for m in re.finditer(r"\b%s\s*\.\s*([xyzwrgba]{1,4})\b" % re.escape(v), expr):
            if "w" in m.group(1) or "a" in m.group(1):
                return True
    return any(re.search(r"\b%s\b(?!\s*\.)" % re.escape(v), expr) for v in scalar)


def color_alpha_use(text, field=None):
    """How a shader uses its colour texture's alpha, read from its source: "opacity" (it becomes the
    surface's opacity: see-through in steps), "test" (only compared with Gfx_AlphaRef to throw a pixel
    away: a hard cut-out, the surface otherwise solid), "none" (not used for either), or None when
    the shader has no colour texture. Follows the sampled value through the shader's own statements."""
    text = text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)
    if field is None:
        field = next((m.group("field") for m in _SAMPLER_RE.finditer(text)
                      if _sampler_role(m.group("field")) == "d"), None)
    if field is None:
        return None
    body = text[text.find("main"):] if "main" in text else text
    body = re.sub(r"(?m)^[ \t]*@\w+[^\n]*$", "", body)
    sample = re.compile(_SAMPLE_CALL_RE.format(field=re.escape(field)))
    vector, scalar = set(), set()              # (names holding the colour sample, or its alpha)
    use = set()
    statements = [st.strip() for st in _STATEMENT_RE.findall(body)]
    for _round in range(3):                    # (a value can be named before it is used: a few passes)
        for st in statements:
            cond = re.match(r"^if\s*\((?P<c>.*)\)\s*discard$", st, re.DOTALL)
            if cond:
                if _alpha_ref(cond.group("c"), vector, scalar):
                    use.add("test")
                continue
            m = _ASSIGN_RE.match(st)
            if not m:
                continue
            name, expr, typ = m.group("name"), m.group("expr"), (m.group("type") or "")
            if sample.search(expr) and "." not in name:
                vector.add(name)
                continue
            if "." not in name and any(re.search(r"\b%s\b(?!\s*\.)" % re.escape(v), expr) for v in vector) \
                    and typ.casefold() in _VECTOR4_TYPES:
                vector.add(name)               # (the whole colour, alpha and all, carried on)
                continue
            if _alpha_ref(expr, vector, scalar):
                if _OPACITY_TARGET_RE.search(name):
                    use.add("opacity")
                elif "." not in name:
                    scalar.add(name)
            elif _OPACITY_TARGET_RE.search(name) and not _CONSTANT_RE.match(expr.strip()):
                use.add("other-opacity")       # (opacity made from something else: another texture, a parameter)
    if "opacity" in use:
        return "opacity"
    if "other-opacity" in use:
        return "other-opacity"
    return "test" if "test" in use else "none"


def deferred_solid_cutout(text):
    """True for a deferred shader that is solid but for an alpha test: every opacity it writes is a
    constant, and its colour alpha is only compared with Gfx_AlphaRef to discard a pixel. Read from
    the shader's source; False whenever that can't be told."""
    text = text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)
    first = text.split("\n", 1)[0]
    return bool(re.search(r"\bdeferred\s*=\s*true\b", first)) and color_alpha_use(text) == "test"



_CH = {"x": "R", "r": "R", "y": "G", "g": "G", "z": "B", "b": "B", "w": "A", "a": "A"}
_IDENT_RE = re.compile(r"\b([A-Za-z_]\w*)\b(?:\s*\.\s*([xyzwrgba]{1,4})\b)?")
_FUNC_WORDS = {"float", "float2", "float3", "float4", "half", "int", "bool", "saturate", "lerp", "clamp",
               "min", "max", "abs", "pow", "sqrt", "step", "smoothstep", "dot", "vec2", "vec3", "vec4",
               "true", "false", "e", "f"}


def output_source(text, output, sampler="Material", base_only=False):
    """Where a deferred shader's output (deferredOut.<output>: "metalness", "roughness"...) comes from,
    read from its source:
      ("constant", value)   every write is a fixed number (or sum of them);
      ("parameter", name, default)  one of the material's parameters (customData.<name>), as is;
      ("channel", "R")      exactly one channel of the `sampler` texture, as sampled (saturate allowed);
      ("base", "G")         (base_only) worked out starting from one channel - effects (weather, wear,
                            a parameter's contrast) laid over it; see _base_of;
      ("computed", {"R"..}) worked out from other values - with the set of `sampler` channels it uses;
      None                  not written, or the source can't be read.
    Follows the shader's own statements (a value named first and used later)."""
    text = text.decode("utf-8", "replace") if isinstance(text, bytes) else str(text)
    body = text[text.find("main"):] if "main" in text else text
    # (@ifdef / @else / @endif lines: both branches kept, the full-quality one - written last - wins)
    body = re.sub(r"(?m)^[ \t]*@\w+[^\n]*$", "", body)
    stmts = [st.strip() for st in _STATEMENT_RE.findall(body)]
    defs = {}                                  # (name -> expression, last write before use is close enough)
    writes = []
    sample_re = re.compile(_SAMPLE_CALL_RE.format(field=re.escape(sampler)))
    samples = set()
    for st in stmts:
        call = re.fullmatch(r"([A-Za-z_]\w*)\s*\((.*)\)", st, re.DOTALL)
        if call and call.group(1) not in _FUNC_WORDS:
            # (a helper that fills its arguments - UnpackNormalAndAO(sample, normal, ao): what it writes
            # depends on everything passed in)
            for arg in (x.strip() for x in call.group(2).split(",")):
                if re.fullmatch(r"[A-Za-z_]\w*", arg) and arg not in defs and arg not in samples:
                    defs[arg] = st
            continue
        m = _ASSIGN_RE.match(st)
        if not m or m.group("op") != "=":
            continue
        name, expr = m.group("name"), m.group("expr").strip()
        if name in ("deferredOut." + output, "out." + output, "extendedOut." + output):
            if re.search(r"\b(?:deferredOut|out|extendedOut)\s*\.\s*%s\b" % re.escape(output), expr):
                continue                       # (a filter over the value just written - roughness AA)
            writes.append((expr, dict(defs), set(samples)))
            continue
        if "." in name:
            continue
        if sample_re.search(expr):
            samples.add(name)
        defs[name] = expr

    def channels(expr, env, smp, memo=None, busy=None):
        """(set of sampler channels, whether anything else - a parameter, another texture - feeds it).
        Each named value is traced once (memo): shaders share values down long chains."""
        memo = {} if memo is None else memo
        busy = set() if busy is None else busy
        chans, other = set(), False
        if sample_re.search(expr):
            return {"R", "G", "B", "A"}, False
        for m in _IDENT_RE.finditer(expr):
            ident, sw = m.group(1), m.group(2)
            if ident in _FUNC_WORDS or re.fullmatch(r"\d+", ident):
                continue
            if ident in smp:
                chans |= {_CH[c] for c in (sw or "xyzw")}
                continue
            if ident in env and ident not in busy:
                if ident not in memo:
                    busy.add(ident)
                    memo[ident] = channels(env[ident], env, smp, memo, busy)
                    busy.discard(ident)
                c2, o2 = memo[ident]
                if sw and c2 == {"R", "G", "B", "A"}:
                    c2 = {_CH[c] for c in sw}
                chans |= c2
                other |= o2
            else:
                other = True
        return chans, other

    if not writes:
        return None

    def fold(expr, env, depth=0):
        """The number an expression of fixed numbers comes to (named values followed), else None."""
        e = re.sub(r"\b(?:float|half)\s*\(", "(", expr)
        for _ in range(12):
            names = [n for n in re.findall(r"\b[A-Za-z_]\w*\b", e)]
            if not names:
                break
            if depth > 6 or any(n not in env for n in names):
                return None
            for n in set(names):
                v = fold(env[n], env, depth + 1)
                if v is None:
                    return None
                e = re.sub(r"\b%s\b" % re.escape(n), "(%r)" % v, e)
        if not re.fullmatch(r"[\d\s.eE+\-*/()]+", e):
            return None
        try:
            return float(eval(e, {"__builtins__": {}}, {}))   # (digits and + - * / only, checked above)
        except Exception:                      # noqa: BLE001
            return None

    consts = [fold(expr, env) for expr, env, _smp in writes]
    if all(c is not None for c in consts):
        return ("constant", consts[-1])
    params = []
    for expr, env, _smp in writes:
        e = expr.strip()
        for _ in range(8):
            m = re.fullmatch(r"(?:saturate\s*\()?\s*([A-Za-z_]\w*)\s*\)?", e)
            if m and m.group(1) in env:
                e = env[m.group(1)].strip()
            else:
                break
        m = re.fullmatch(r"(?:saturate\s*\()?\s*customData\s*\.\s*(\w+)\s*\)?", e)
        params.append(m.group(1) if m else None)
    if params and all(params) and len(set(params)) == 1:
        default = next((q["default"] for q in parse_shader_source(text)["parameters"] if q["field"] == params[0]), None)
        return ("parameter", params[0], default if isinstance(default, (int, float)) else None)
    all_ch, any_other, direct = set(), False, []
    for expr, env, smp in writes:
        e = expr.strip()
        e2 = re.sub(r"^saturate\s*\((.*)\)$", r"\1", e).strip()
        for _ in range(8):
            m = re.fullmatch(r"([A-Za-z_]\w*)(?:\s*\.\s*([xyzwrgba]))?", e2)
            if m and m.group(1) in env and not m.group(2) and m.group(1) not in smp:
                e2 = re.sub(r"^saturate\s*\((.*)\)$", r"\1", env[m.group(1)].strip()).strip()
            else:
                break
        m = re.fullmatch(r"([A-Za-z_]\w*)\s*\.\s*([xyzwrgba])", e2)
        if m and m.group(1) in smp:
            direct.append(_CH[m.group(2)])
        c, o = channels(e, env, smp)
        all_ch |= c
        any_other |= o
    if direct and len(direct) == len(writes) and len(set(direct)) == 1:
        return ("channel", direct[0])
    if base_only:
        bases = {_base_of(expr, env, smp) for expr, env, smp in writes}
        if len(bases) == 1 and None not in bases:
            return ("base", bases.pop())
    return ("computed", frozenset(all_ch))


def _base_of(expr, env, smp, depth=0):
    """The mask channel a computed value starts from, following its base: lerp's first argument
    (what the other arguments blend away from), the one value that isn't a fixed number or a material
    parameter in a sum or product, the first argument of saturate / clamp / pow / max / min. -> "R"..
    or None (several values that vary, or something other than the mask)."""
    if depth > 40:
        return None
    e = expr.strip()
    while e.startswith("(") and e.endswith(")") and _balanced(e[1:-1]):
        e = e[1:-1].strip()
    e = re.sub(r"^(?:float|half)\s*\(\s*(.*)\s*\)$", r"\1", e)
    m = re.fullmatch(r"([A-Za-z_]\w*)\s*\.\s*([xyzwrgba])", e)
    if m and m.group(1) in smp:
        return _CH[m.group(2)]
    m = re.fullmatch(r"[A-Za-z_]\w*", e)
    if m:
        return _base_of(env[e], env, smp, depth + 1) if e in env and e not in smp else None
    m = re.fullmatch(r"(lerp|saturate|clamp|pow|max|min|abs)\s*\((.*)\)", e, re.DOTALL)
    if m:
        args = _split_args(m.group(2))
        return _base_of(args[0], env, smp, depth + 1) if args else None
    parts = _split_top(e, "+-*/")
    if len(parts) > 1:
        varying = [x for x in parts if not _fixed(x, env)]
        if len(varying) == 1:
            return _base_of(varying[0], env, smp, depth + 1)
    return None


def _balanced(s):
    d = 0
    for c in s:
        d += c == "("
        d -= c == ")"
        if d < 0:
            return False
    return d == 0


def _split_args(s):
    out, d, cur = [], 0, ""
    for c in s:
        if c == "," and d == 0:
            out.append(cur.strip())
            cur = ""
            continue
        d += c == "("
        d -= c == ")"
        cur += c
    if cur.strip():
        out.append(cur.strip())
    return out


def _split_top(s, ops):
    out, d, cur = [], 0, ""
    for i, c in enumerate(s):
        if c in ops and d == 0 and cur.strip() and not (c == "-" and cur.rstrip().endswith(("e", "E")) and cur.rstrip()[-2:-1].isdigit()):
            out.append(cur.strip())
            cur = ""
            continue
        d += c == "("
        d -= c == ")"
        cur += c
    if cur.strip():
        out.append(cur.strip())
    return out


def _fixed(x, env, depth=0):
    """A fixed number or a material parameter (customData.<name>), named values followed."""
    x = x.strip()
    if re.fullmatch(r"(?:float|half)?\s*\(?\s*[-+]?[\d.]+(?:[eE][-+]?\d+)?\s*\)?", x):
        return True
    if re.fullmatch(r"customData\s*\.\s*\w+(?:\s*\.\s*[xyzw])?", x):
        return True
    if re.fullmatch(r"[A-Za-z_]\w*", x) and x in env and depth < 8:
        return _fixed(env[x], env, depth + 1)
    return False


__all__ = ("parse_shader_source", "color_alpha_use", "deferred_solid_cutout", "output_source")
