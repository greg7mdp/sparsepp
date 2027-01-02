# LLDB formatters (summaries & synthetic children providers) for sparsepp
# https://github.com/greg7mdp/sparsepp
#
# Supports:
#   - Hash containers: spp::sparse_hash_map, spp::sparse_hash_set
#   - Underlying sparse storage: spp::sparsetable, spp::sparsegroup
#   - Iterators: spp::Two_d_iterator, spp::Two_d_destructive_iterator,
#       spp::table_iterator, spp::const_table_iterator
#   - Smart pointer: spp_sptr
#   - Works with both SPP_GROUP_SIZE=32 and 64, and with/without SPP_STORE_NUM_ITEMS
#
# Usage (in LLDB or ~/.lldbinit):
#   command script import /path/to/sparsepp/spp_lldb.py

import struct
import lldb

_GROUP_CHUNK = 256
_UINT_FMT = {1: "B", 2: "H", 4: "I", 8: "Q"}


def _endian(process):
    return ">" if process and process.GetByteOrder() == lldb.eByteOrderBig else "<"


def _non_synth(val):
    ns = val.GetNonSyntheticValue()
    return ns if ns and ns.IsValid() else val


def _unwrap(valobj):
    raw = _non_synth(valobj)
    if raw.TypeIsPointerType():
        if raw.GetValueAsUnsigned(0) == 0:
            return None
        raw = _non_synth(raw.Dereference())
    return raw if raw and raw.IsValid() else None


def _canon(sb_type):
    t = sb_type.GetUnqualifiedType()
    if t.IsReferenceType():
        t = t.GetDereferencedType().GetUnqualifiedType()
    return t.GetCanonicalType()


def _get_nested(val, *names):
    for n in names:
        if not val or not val.IsValid():
            return None
        val = val.GetChildMemberWithName(n)
    return val if val and val.IsValid() else None


def _is_pair_type(sb_type):
    head = (_canon(sb_type).GetName() or "").split("<", 1)[0]
    return head == "std::pair" or (head.startswith("std::__") and head.endswith("::pair"))


def _popcount(x):
    return bin(x).count("1")


def _fmt_val(val):
    if not val or not val.IsValid():
        return "{?}"
    return val.GetSummary() or (val.GetValue() if val.GetValue() is not None else "{...}")


def _fmt_pair(pair_val):
    f, s = pair_val.GetChildMemberWithName("first"), pair_val.GetChildMemberWithName("second")
    return f"(first = {_fmt_val(f)}, second = {_fmt_val(s)})"


def _group_layout(process, group_type):
    """Extract exact field offsets and sizes from spp::sparsegroup<T, Alloc>."""
    gt = _canon(group_type)
    offs = {}
    elem_type = None
    ptr_size = process.GetAddressByteSize() if process else 8
    bm_size = 4
    for i in range(gt.GetNumberOfFields()):
        f = gt.GetFieldAtIndex(i)
        name = f.GetName()
        if name in ("_group", "_bitmap", "_num_buckets"):
            offs[name] = f.GetOffsetInBytes()
            ft = _canon(f.GetType())
            if name == "_group":
                ptr_size = ft.GetByteSize()
                elem_type = ft.GetPointeeType()
            elif name == "_bitmap":
                bm_size = ft.GetByteSize()
    if "_group" not in offs or "_bitmap" not in offs or elem_type is None or not elem_type.IsValid():
        return None
    e = _endian(process)
    return {
        "group_sizeof": gt.GetByteSize(),
        "ptr_size": ptr_size,
        "sentinel": (1 << (8 * ptr_size)) - 1,
        "ptr_fmt": e + _UINT_FMT[ptr_size],
        "bm_fmt": e + _UINT_FMT[bm_size],
        "bits": bm_size * 8,
        "off_group": offs["_group"],
        "off_bm": offs["_bitmap"],
        "off_nb": offs.get("_num_buckets"),
        "elem_type": elem_type,
        "elem_size": elem_type.GetByteSize(),
        "is_pair": _is_pair_type(elem_type),
    }


def _read_group_meta(process, addr, gl):
    err = lldb.SBError()
    raw = process.ReadMemory(addr, gl["group_sizeof"], err)
    if err.Fail() or not raw or len(raw) < gl["group_sizeof"]:
        return None
    grp_ptr = struct.unpack_from(gl["ptr_fmt"], raw, gl["off_group"])[0]
    bm = struct.unpack_from(gl["bm_fmt"], raw, gl["off_bm"])[0]
    nb = raw[gl["off_nb"]] if gl["off_nb"] is not None else None
    return grp_ptr, bm, nb


def _validate_sparsetable(table_raw):
    if table_raw is None:
        return False, 0, 0, 0, 0, None
    fg = _get_nested(table_raw, "_first_group")
    lg = _get_nested(table_raw, "_last_group")
    tsv = _get_nested(table_raw, "_table_size")
    nbv = _get_nested(table_raw, "_num_buckets")
    if not (fg and lg and tsv and nbv):
        return False, 0, 0, 0, 0, None

    proc = table_raw.GetProcess()
    gl = _group_layout(proc, fg.GetType().GetPointeeType())
    if gl is None or gl["group_sizeof"] <= 0:
        return False, 0, 0, 0, 0, None

    fg_a, lg_a = fg.GetValueAsUnsigned(0), lg.GetValueAsUnsigned(0)
    table_sz, num_items = tsv.GetValueAsUnsigned(0), nbv.GetValueAsUnsigned(0)

    if num_items > table_sz:
        return False, 0, 0, 0, 0, None
    if table_sz == 0:
        return (num_items == 0 and fg_a == 0 and lg_a == 0), 0, 0, 0, 0, gl

    if fg_a == 0 or lg_a <= fg_a or (lg_a - fg_a) % gl["group_sizeof"] != 0:
        return False, 0, 0, 0, 0, None
    num_groups = (lg_a - fg_a) // gl["group_sizeof"]
    if num_groups != (table_sz - 1) // gl["bits"] + 1:
        return False, 0, 0, 0, 0, None

    # Verify end-marker sentinel at _last_group->_group == (value_type*)-1.
    if not proc or not proc.IsValid():
        return False, 0, 0, 0, 0, None
    err = lldb.SBError()
    end_raw = proc.ReadMemory(lg_a + gl["off_group"], gl["ptr_size"], err)
    if err.Fail() or not end_raw or len(end_raw) < gl["ptr_size"]:
        return False, 0, 0, 0, 0, None
    if struct.unpack(gl["ptr_fmt"], end_raw)[0] != gl["sentinel"]:
        return False, 0, 0, 0, 0, None

    return True, num_items, table_sz, fg_a, num_groups, gl


def _table_from_container(raw):
    if raw is None:
        return None
    rep = raw.GetChildMemberWithName("rep")
    if rep and rep.IsValid():
        return rep.GetChildMemberWithName("table")
    return raw


# ---------------------------------------------------------------------------
# Summaries & synthetic providers: sparse_hash_{map,set}, sparsetable
# ---------------------------------------------------------------------------

def hash_summary(valobj, internal_dict):
    raw = _unwrap(valobj)
    if raw is None:
        return "nullptr"
    ok, size = _validate_sparsetable(_table_from_container(raw))[:2]
    return f"size={size}" if ok else "<uninitialized>"


def sparsetable_summary(valobj, internal_dict):
    raw = _unwrap(valobj)
    if raw is None:
        return "nullptr"
    ok, size, table_sz = _validate_sparsetable(raw)[:3]
    return f"size={size}, buckets={table_sz}" if ok else "<uninitialized>"


class _TableSynthBase:
    """Lazy chunk-scanning synthetic provider for sparse_hash_{map,set} and sparsetable."""

    def __init__(self, valobj, sparse_names):
        self.valobj = valobj
        self._sparse_names = sparse_names
        self._valid = False
        self._size = 0
        self.update()

    def update(self):
        self._valid, self._size = False, 0
        self._fg_a, self._num_groups, self._gl = 0, 0, None
        self._entries, self._pos_to_idx, self._scan_group = [], {}, 0

        raw = _unwrap(self.valobj)
        ok, size, _, fg_a, num_groups, gl = _validate_sparsetable(_table_from_container(raw))
        if ok:
            self._valid, self._size = True, size
            self._fg_a, self._num_groups, self._gl = fg_a, num_groups, gl
        return False

    def has_children(self):
        return self._valid and self._size > 0

    def num_children(self, max_children=None):
        if not self._valid:
            return 0
        return min(self._size, max_children) if max_children is not None else self._size

    def _scan_until(self, target_index):
        if len(self._entries) > target_index or not self._valid or self._size == 0:
            return
        proc = self.valobj.GetProcess()
        if not proc or not proc.IsValid():
            return
        gl = self._gl
        gsz, ptr_fmt, bm_fmt = gl["group_sizeof"], gl["ptr_fmt"], gl["bm_fmt"]
        off_g, off_bm, off_nb = gl["off_group"], gl["off_bm"], gl["off_nb"]
        sentinel, esz, bits = gl["sentinel"], gl["elem_size"], gl["bits"]
        err = lldb.SBError()

        while (
            len(self._entries) <= target_index
            and len(self._entries) < self._size
            and self._scan_group < self._num_groups
        ):
            chunk_n = min(_GROUP_CHUNK, self._num_groups - self._scan_group)
            buf = proc.ReadMemory(self._fg_a + self._scan_group * gsz, chunk_n * gsz, err)
            if err.Fail() or not buf:
                self._scan_group = self._num_groups
                return
            avail = len(buf) // gsz
            for i in range(avail):
                base = i * gsz
                grp_ptr = struct.unpack_from(ptr_fmt, buf, base + off_g)[0]
                bm = struct.unpack_from(bm_fmt, buf, base + off_bm)[0]
                cnt = _popcount(bm)
                if off_nb is not None and buf[base + off_nb] != cnt:
                    self._scan_group = self._num_groups
                    return
                if cnt == 0:
                    continue
                if grp_ptr == 0 or grp_ptr == sentinel:
                    self._scan_group = self._num_groups
                    return
                if self._sparse_names:
                    tmp, offset = bm, 0
                    grp_base = (self._scan_group + i) * bits
                    while tmp and len(self._entries) < self._size:
                        lsb = tmp & -tmp
                        pos = grp_base + (lsb.bit_length() - 1)
                        self._pos_to_idx[pos] = len(self._entries)
                        self._entries.append((pos, grp_ptr + offset * esz))
                        offset += 1
                        tmp ^= lsb
                else:
                    for offset in range(cnt):
                        if len(self._entries) >= self._size:
                            break
                        self._entries.append((len(self._entries), grp_ptr + offset * esz))
            self._scan_group += max(avail, 1)

    def get_child_index(self, name):
        try:
            n = int(name.lstrip("[").rstrip("]"))
        except (ValueError, AttributeError):
            return -1
        if not self._sparse_names:
            return n if 0 <= n < self._size else -1
        if n in self._pos_to_idx:
            return self._pos_to_idx[n]
        self._scan_until(self._size - 1)
        return self._pos_to_idx.get(n, -1)

    def get_child_at_index(self, index):
        if not self._valid or not (0 <= index < self._size):
            return None
        self._scan_until(index)
        if index >= len(self._entries):
            return None
        label, addr = self._entries[index]
        return self.valobj.CreateValueFromAddress(f"[{label}]", addr, self._gl["elem_type"])


class HashSyntheticProvider(_TableSynthBase):
    def __init__(self, valobj, internal_dict):
        super().__init__(valobj, sparse_names=False)


class SparsetableSyntheticProvider(_TableSynthBase):
    def __init__(self, valobj, internal_dict):
        super().__init__(valobj, sparse_names=True)


# ---------------------------------------------------------------------------
# sparsegroup summary & synthetic provider
# ---------------------------------------------------------------------------

def _validate_sparsegroup(raw):
    if raw is None:
        return "invalid", 0, 0, 0, None
    gl = _group_layout(raw.GetProcess(), raw.GetType())
    if gl is None:
        return "invalid", 0, 0, 0, None
    gv, bmv = _get_nested(raw, "_group"), _get_nested(raw, "_bitmap")
    if not (gv and bmv):
        return "invalid", 0, 0, 0, gl
    grp_ptr, bm = gv.GetValueAsUnsigned(0), bmv.GetValueAsUnsigned(0)
    if grp_ptr == gl["sentinel"]:
        return "marker", 0, 0, 0, gl
    cnt = _popcount(bm)
    if gl["off_nb"] is not None:
        nbv = _get_nested(raw, "_num_buckets")
        if nbv is None or nbv.GetValueAsUnsigned(0) != cnt:
            return "invalid", 0, 0, 0, gl
    if (cnt == 0 and grp_ptr != 0) or (cnt > 0 and grp_ptr == 0):
        return "invalid", 0, 0, 0, gl
    return "ok", cnt, grp_ptr, bm, gl


def sparsegroup_summary(valobj, internal_dict):
    raw = _unwrap(valobj)
    if raw is None:
        return "nullptr"
    state, cnt = _validate_sparsegroup(raw)[:2]
    if state == "marker":
        return "<end marker>"
    return f"size={cnt}" if state == "ok" else "<uninitialized>"


class SparsegroupSyntheticProvider:
    def __init__(self, valobj, internal_dict):
        self.valobj = valobj
        self._entries, self._pos_to_idx, self._gl = [], {}, None
        self.update()

    def update(self):
        self._entries, self._pos_to_idx, self._gl = [], {}, None
        state, cnt, grp_ptr, bm, gl = _validate_sparsegroup(_unwrap(self.valobj))
        if state != "ok" or cnt == 0:
            return False
        self._gl = gl
        tmp, offset = bm, 0
        while tmp:
            lsb = tmp & -tmp
            pos = lsb.bit_length() - 1
            self._pos_to_idx[pos] = len(self._entries)
            self._entries.append((pos, grp_ptr + offset * gl["elem_size"]))
            offset += 1
            tmp ^= lsb
        return False

    def has_children(self):
        return len(self._entries) > 0

    def num_children(self, max_children=None):
        n = len(self._entries)
        return min(n, max_children) if max_children is not None else n

    def get_child_index(self, name):
        try:
            return self._pos_to_idx.get(int(name.lstrip("[").rstrip("]")), -1)
        except (ValueError, AttributeError):
            return -1

    def get_child_at_index(self, index):
        if not (0 <= index < len(self._entries)):
            return None
        pos, addr = self._entries[index]
        return self.valobj.CreateValueFromAddress(f"[{pos}]", addr, self._gl["elem_type"])


# ---------------------------------------------------------------------------
# Iterators & spp_sptr
# ---------------------------------------------------------------------------

def _resolve_two_d_iter(raw):
    if raw is None:
        return "nullptr", None, False
    row, col = _get_nested(raw, "row_current"), _get_nested(raw, "col_current")
    if row is None or col is None:
        return "<invalid>", None, False
    row_a, col_a = row.GetValueAsUnsigned(0), col.GetValueAsUnsigned(0)
    if row_a == 0:
        return "end() / unset", None, False
    proc = raw.GetProcess()
    gl = _group_layout(proc, row.GetType().GetPointeeType())
    if gl is None or not proc or not proc.IsValid():
        return "<unreadable>", None, False
    meta = _read_group_meta(proc, row_a, gl)
    if meta is None:
        return "<unreadable>", None, gl["is_pair"]
    grp_ptr, bm, nb = meta
    if grp_ptr == gl["sentinel"]:
        return "end()", None, gl["is_pair"]
    cnt, esz = _popcount(bm), gl["elem_size"]
    if (nb is not None and nb != cnt) or cnt == 0 or grp_ptr == 0:
        return "<invalidated>", None, gl["is_pair"]
    if col_a < grp_ptr or col_a >= grp_ptr + cnt * esz or (esz > 0 and (col_a - grp_ptr) % esz != 0):
        return "<invalidated>", None, gl["is_pair"]
    elem_t = col.GetType().GetPointeeType()
    return None, raw.CreateValueFromAddress("value", col_a, elem_t), _is_pair_type(elem_t)


def _resolve_table_iter(raw):
    if raw is None:
        return "nullptr", None, False
    tv, pv = _get_nested(raw, "table"), _get_nested(raw, "pos")
    if tv is None or pv is None:
        return "<invalid>", None, False
    if tv.GetValueAsUnsigned(0) == 0:
        return "end() / unset", None, False
    pos = pv.GetValueAsUnsigned(0)
    ok, _, table_sz, fg_a, num_groups, gl = _validate_sparsetable(_unwrap(tv))
    if not ok:
        return "<invalid>", None, False
    if pos >= table_sz:
        return "end()", None, gl["is_pair"]
    g_idx, bit_pos = divmod(pos, gl["bits"])
    if g_idx >= num_groups:
        return "end()", None, gl["is_pair"]
    meta = _read_group_meta(raw.GetProcess(), fg_a + g_idx * gl["group_sizeof"], gl)
    if meta is None:
        return "<unreadable>", None, gl["is_pair"]
    grp_ptr, bm, nb = meta
    if not (bm & (1 << bit_pos)):
        return f"<empty bucket [{pos}]>", None, gl["is_pair"]
    cnt = _popcount(bm)
    if (nb is not None and nb != cnt) or grp_ptr == 0 or grp_ptr == gl["sentinel"]:
        return "<invalid>", None, gl["is_pair"]
    offset = _popcount(bm & ((1 << bit_pos) - 1))
    addr = grp_ptr + offset * gl["elem_size"]
    return None, raw.CreateValueFromAddress("value", addr, gl["elem_type"]), gl["is_pair"]


def _elem_summary(valobj, resolver):
    status, elem, is_map = resolver(_unwrap(valobj))
    if status is not None:
        return status
    if not elem or not elem.IsValid():
        return "<invalid>"
    return _fmt_pair(elem) if is_map else _fmt_val(elem)


def two_d_iterator_summary(v, d): return _elem_summary(v, _resolve_two_d_iter)
def table_iterator_summary(v, d): return _elem_summary(v, _resolve_table_iter)


class _ElementSynth:
    def __init__(self, valobj, resolver):
        self.valobj = valobj
        self._resolver = resolver
        self._children = []
        self.update()

    def update(self):
        self._children = []
        status, elem, is_map = self._resolver(_unwrap(self.valobj))
        if status is not None or not elem or not elem.IsValid():
            return False
        if is_map:
            for k in ("first", "second"):
                c = elem.GetChildMemberWithName(k)
                if c and c.IsValid():
                    self._children.append(c)
        else:
            self._children.append(elem)
        return False

    def has_children(self): return len(self._children) > 0
    def num_children(self, max_children=None):
        n = len(self._children)
        return min(n, max_children) if max_children is not None else n
    def get_child_index(self, name):
        for i, c in enumerate(self._children):
            if c.GetName() == name:
                return i
        return -1
    def get_child_at_index(self, index):
        return self._children[index] if 0 <= index < len(self._children) else None


class TwoDIteratorSyntheticProvider(_ElementSynth):
    def __init__(self, v, d): super().__init__(v, _resolve_two_d_iter)


class TableIteratorSyntheticProvider(_ElementSynth):
    def __init__(self, v, d): super().__init__(v, _resolve_table_iter)


def _resolve_sptr(raw):
    pv = _get_nested(raw, "_p")
    if pv is None or pv.GetValueAsUnsigned(0) == 0:
        return "nullptr", None, False
    d = pv.Dereference()
    if not d or not d.IsValid():
        return "<unreadable>", None, False
    return None, raw.CreateValueFromAddress("value", d.GetLoadAddress(), d.GetType()), False


def sptr_summary(valobj, internal_dict):
    raw = _unwrap(valobj)
    if raw is None:
        return "nullptr"
    pv = _get_nested(raw, "_p")
    if pv is None or pv.GetValueAsUnsigned(0) == 0:
        return "nullptr"
    deref = pv.Dereference()
    cnt_v = deref.GetChildMemberWithName("_cnt") if deref and deref.IsValid() else None
    if cnt_v and cnt_v.IsValid():
        return f"refs={cnt_v.GetValueAsUnsigned(0)}, {pv.GetValue()}"
    return pv.GetValue() or "<valid>"


class SptrSyntheticProvider(_ElementSynth):
    def __init__(self, v, d): super().__init__(v, _resolve_sptr)


# ---------------------------------------------------------------------------
# Registration
# ---------------------------------------------------------------------------

_REGISTRATIONS = (
    (r"^spp::sparse_hash_(map|set)<.*>$", "hash_summary", "HashSyntheticProvider", True),
    (r"^spp::sparsetable<.*>$", "sparsetable_summary", "SparsetableSyntheticProvider", True),
    (r"^spp::sparsegroup<.*>$", "sparsegroup_summary", "SparsegroupSyntheticProvider", True),
    (r"^spp::Two_d_(destructive_)?iterator<.*>$", "two_d_iterator_summary", "TwoDIteratorSyntheticProvider", False),
    (r"^spp::(const_)?table_iterator<.*>$", "table_iterator_summary", "TableIteratorSyntheticProvider", False),
    (r"^spp_sptr<.*>$", "sptr_summary", "SptrSyntheticProvider", False),
)


def __lldb_init_module(debugger, internal_dict):
    mod = __name__
    for pattern, sfn, scls, expand in _REGISTRATIONS:
        exp = " --expand" if expand else ""
        debugger.HandleCommand(f'type summary add --regex "{pattern}" --python-function {mod}.{sfn}{exp} --category spp')
        debugger.HandleCommand(f'type synthetic add --regex "{pattern}" --python-class {mod}.{scls} --category spp')
    debugger.HandleCommand("type category enable spp")
