# GDB pretty-printers for sparsepp (https://github.com/greg7mdp/sparsepp)
#
# Supports:
#   - Hash containers: spp::sparse_hash_map, spp::sparse_hash_set
#   - Underlying sparse storage: spp::sparsetable, spp::sparsegroup
#   - Iterators: spp::Two_d_iterator, spp::Two_d_destructive_iterator,
#       spp::table_iterator, spp::const_table_iterator
#   - Smart pointer: spp_sptr
#   - Works with both SPP_GROUP_SIZE=32 and 64, and with/without SPP_STORE_NUM_ITEMS
#
# Usage (in GDB or ~/.gdbinit):
#   source /path/to/sparsepp/spp_gdb.py

import struct
import gdb
import gdb.printing


def build_pretty_printer():
    """Build the spp pretty-printer collection (self-contained so `source`ing
    multiple visualizer files into GDB's global namespace cannot collide)."""

    GROUP_CHUNK = 256
    UINT_FMT = {1: "B", 2: "H", 4: "I", 8: "Q"}
    REF_CODES = (gdb.TYPE_CODE_REF, getattr(gdb, "TYPE_CODE_RVALUE_REF", -1))

    def strip_type(t):
        t = t.unqualified().strip_typedefs()
        while t.code in REF_CODES:
            t = t.target().unqualified().strip_typedefs()
        return t

    def type_tag(t):
        st = strip_type(t)
        return st.tag or str(st)

    def endian():
        try:
            return ">" if "big endian" in gdb.execute("show endian", to_string=True) else "<"
        except gdb.error:
            return "<"

    def plural(n, s="element", p="elements"):
        return f"1 {s}" if n == 1 else f"{n} {p}"

    def is_pair_type(t):
        head = type_tag(t).split("<", 1)[0]
        return head == "std::pair" or (head.startswith("std::__") and head.endswith("::pair"))

    def popcount(x):
        return bin(x).count("1")

    def group_layout(group_t):
        """Extract exact field offsets and sizes from spp::sparsegroup<T, Alloc>."""
        gt = strip_type(group_t)
        offs = {}
        elem_ptr_t = None
        bm_size = 4
        for f in gt.fields():
            if f.name in ("_group", "_bitmap", "_num_buckets") and getattr(f, "bitpos", None) is not None:
                offs[f.name] = f.bitpos // 8
                if f.name == "_group":
                    elem_ptr_t = strip_type(f.type)
                elif f.name == "_bitmap":
                    bm_size = strip_type(f.type).sizeof
        if "_group" not in offs or "_bitmap" not in offs or elem_ptr_t is None:
            raise ValueError(f"Unexpected sparsegroup layout: {gt}")
        ptr_size = elem_ptr_t.sizeof
        elem_t = elem_ptr_t.target()
        e = endian()
        return {
            "group_sizeof": gt.sizeof,
            "ptr_size": ptr_size,
            "sentinel": (1 << (8 * ptr_size)) - 1,
            "ptr_fmt": e + UINT_FMT[ptr_size],
            "bm_fmt": e + UINT_FMT[bm_size],
            "bits": bm_size * 8,
            "off_group": offs["_group"],
            "off_bm": offs["_bitmap"],
            "off_nb": offs.get("_num_buckets"),
            "elem_ptr_t": elem_ptr_t,
            "elem_size": elem_t.sizeof,
            "is_pair": is_pair_type(elem_t),
        }

    def read_group_meta(inf, addr, gl):
        raw = bytes(inf.read_memory(addr, gl["group_sizeof"]))
        grp_ptr = struct.unpack_from(gl["ptr_fmt"], raw, gl["off_group"])[0]
        bm = struct.unpack_from(gl["bm_fmt"], raw, gl["off_bm"])[0]
        nb = raw[gl["off_nb"]] if gl["off_nb"] is not None else None
        return grp_ptr, bm, nb

    # -- sparsetable / sparse_hash_{map,set} --------------------------------

    def validate_sparsetable(table_val):
        try:
            fg, lg = table_val["_first_group"], table_val["_last_group"]
            table_sz = int(table_val["_table_size"])
            num_items = int(table_val["_num_buckets"])
            gl = group_layout(strip_type(fg.type).target())
        except (gdb.error, ValueError, KeyError):
            return False, 0, 0, 0, 0, None

        fg_a, lg_a = int(fg), int(lg)
        if table_sz < 0 or num_items < 0 or num_items > table_sz:
            return False, 0, 0, 0, 0, None
        if table_sz == 0:
            return (num_items == 0 and fg_a == 0 and lg_a == 0), 0, 0, 0, 0, gl

        if fg_a == 0 or lg_a <= fg_a or (lg_a - fg_a) % gl["group_sizeof"] != 0:
            return False, 0, 0, 0, 0, None
        num_groups = (lg_a - fg_a) // gl["group_sizeof"]
        expected_groups = (table_sz - 1) // gl["bits"] + 1
        if num_groups != expected_groups:
            return False, 0, 0, 0, 0, None

        # Verify end-marker sentinel at _last_group->_group == (value_type*)-1.
        try:
            inf = gdb.selected_inferior()
            end_raw = bytes(inf.read_memory(lg_a + gl["off_group"], gl["ptr_size"]))
            if struct.unpack(gl["ptr_fmt"], end_raw)[0] != gl["sentinel"]:
                return False, 0, 0, 0, 0, None
        except gdb.MemoryError:
            return False, 0, 0, 0, 0, None

        return True, num_items, table_sz, fg_a, num_groups, gl

    def iter_sparsetable(table_val, with_pos=False):
        ok, num_items, _, fg_a, num_groups, gl = validate_sparsetable(table_val)
        if not ok or num_items == 0:
            return
        inf = gdb.selected_inferior()
        gsz, ptr_fmt, bm_fmt = gl["group_sizeof"], gl["ptr_fmt"], gl["bm_fmt"]
        off_g, off_bm, off_nb = gl["off_group"], gl["off_bm"], gl["off_nb"]
        sentinel, elem_ptr_t, elem_sz, bits = gl["sentinel"], gl["elem_ptr_t"], gl["elem_size"], gl["bits"]

        yielded, g_idx = 0, 0
        while g_idx < num_groups and yielded < num_items:
            chunk_n = min(GROUP_CHUNK, num_groups - g_idx)
            try:
                buf = bytes(inf.read_memory(fg_a + g_idx * gsz, chunk_n * gsz))
            except gdb.MemoryError:
                return
            for i in range(chunk_n):
                base = i * gsz
                grp_ptr = struct.unpack_from(ptr_fmt, buf, base + off_g)[0]
                bm = struct.unpack_from(bm_fmt, buf, base + off_bm)[0]
                cnt = popcount(bm)
                if off_nb is not None and buf[base + off_nb] != cnt:
                    return
                if cnt == 0:
                    continue
                if grp_ptr == 0 or grp_ptr == sentinel:
                    return
                if with_pos:
                    tmp, offset = bm, 0
                    grp_base = (g_idx + i) * bits
                    while tmp and yielded < num_items:
                        lsb = tmp & -tmp
                        pos = grp_base + (lsb.bit_length() - 1)
                        try:
                            val = gdb.Value(grp_ptr + offset * elem_sz).cast(elem_ptr_t).dereference()
                        except gdb.MemoryError:
                            return
                        yield pos, val
                        yielded += 1
                        offset += 1
                        tmp ^= lsb
                else:
                    for offset in range(cnt):
                        try:
                            val = gdb.Value(grp_ptr + offset * elem_sz).cast(elem_ptr_t).dereference()
                        except gdb.MemoryError:
                            return
                        yield val
                        yielded += 1
                        if yielded >= num_items:
                            return
            g_idx += chunk_n

    # -- Container printers -------------------------------------------------

    class HashContainerPrinter:
        def __init__(self, val, name, is_map):
            self.val, self.name, self.is_map = val, name, is_map

        def _table(self):
            return self.val["rep"]["table"]

        def to_string(self):
            try:
                ok, size = validate_sparsetable(self._table())[:2]
            except gdb.error:
                ok, size = False, 0
            return f"{self.name} with {plural(size)}" if ok else f"{self.name} <uninitialized>"

        def children(self):
            try:
                it = iter_sparsetable(self._table())
            except gdb.error:
                return
            if self.is_map:
                for i, elem in enumerate(it):
                    yield (str(2 * i), elem["first"])
                    yield (str(2 * i + 1), elem["second"])
            else:
                for i, elem in enumerate(it):
                    yield (str(i), elem)

        def display_hint(self):
            return "map" if self.is_map else "array"

    class SparsetablePrinter:
        def __init__(self, val):
            self.val = val

        def to_string(self):
            ok, size, table_sz = validate_sparsetable(self.val)[:3]
            if not ok:
                return "spp::sparsetable <uninitialized>"
            return f"spp::sparsetable with {plural(size)} (buckets = {table_sz})"

        def children(self):
            for pos, elem in iter_sparsetable(self.val, with_pos=True):
                yield (f"[{pos}]", elem)

    class SparsegroupPrinter:
        def __init__(self, val):
            self.val = val

        def _info(self):
            try:
                gl = group_layout(self.val.type)
                grp_ptr = int(self.val["_group"]) & gl["sentinel"]
                bm = int(self.val["_bitmap"])
                nb = int(self.val["_num_buckets"]) if gl["off_nb"] is not None else None
            except (gdb.error, ValueError, KeyError):
                return "invalid", 0, 0, 0, None
            if grp_ptr == gl["sentinel"]:
                return "marker", 0, 0, 0, gl
            cnt = popcount(bm)
            if (nb is not None and nb != cnt) or (cnt == 0 and grp_ptr != 0) or (cnt > 0 and grp_ptr == 0):
                return "invalid", 0, 0, 0, gl
            return "ok", cnt, grp_ptr, bm, gl

        def to_string(self):
            state, cnt = self._info()[:2]
            if state == "marker":
                return "spp::sparsegroup <end marker>"
            if state != "ok":
                return "spp::sparsegroup <uninitialized>"
            return f"spp::sparsegroup with {plural(cnt)}"

        def children(self):
            state, cnt, grp_ptr, bm, gl = self._info()
            if state != "ok" or cnt == 0:
                return
            tmp, offset = bm, 0
            while tmp:
                lsb = tmp & -tmp
                bit_pos = lsb.bit_length() - 1
                try:
                    val = gdb.Value(grp_ptr + offset * gl["elem_size"]).cast(gl["elem_ptr_t"]).dereference()
                except gdb.MemoryError:
                    return
                yield (f"[{bit_pos}]", val)
                offset += 1
                tmp ^= lsb

    # -- Iterator & smart-pointer printers ----------------------------------

    class ElementPrinter:
        def __init__(self, val, resolver):
            self._status, self._elem, self._is_map = resolver(val)

        def to_string(self):
            return self._status

        def children(self):
            if self._status is not None or self._elem is None:
                return []
            if self._is_map:
                return [("first", self._elem["first"]), ("second", self._elem["second"])]
            return [("value", self._elem)]

    def resolve_two_d_iter(val):
        try:
            row, col = val["row_current"], val["col_current"]
            row_a, col_a = int(row), int(col)
        except gdb.error:
            return "<invalid>", None, False
        if row_a == 0:
            return "end() / unset", None, False
        try:
            gl = group_layout(strip_type(row.type).target())
            grp_ptr, bm, nb = read_group_meta(gdb.selected_inferior(), row_a, gl)
        except (gdb.error, gdb.MemoryError, ValueError, KeyError):
            return "<unreadable>", None, False
        if grp_ptr == gl["sentinel"]:
            return "end()", None, gl["is_pair"]
        cnt = popcount(bm)
        if (nb is not None and nb != cnt) or cnt == 0 or grp_ptr == 0:
            return "<invalidated>", None, gl["is_pair"]
        esz = gl["elem_size"]
        if col_a < grp_ptr or col_a >= grp_ptr + cnt * esz or (esz > 0 and (col_a - grp_ptr) % esz != 0):
            return "<invalidated>", None, gl["is_pair"]
        try:
            elem = col.dereference()
        except gdb.MemoryError:
            return "<unreadable>", None, gl["is_pair"]
        return None, elem, is_pair_type(elem.type)

    def resolve_table_iter(val):
        try:
            tbl_ptr, pos = val["table"], int(val["pos"])
        except gdb.error:
            return "<invalid>", None, False
        if int(tbl_ptr) == 0:
            return "end() / unset", None, False
        try:
            ok, _, table_sz, fg_a, num_groups, gl = validate_sparsetable(tbl_ptr.dereference())
        except gdb.MemoryError:
            return "<unreadable>", None, False
        if not ok:
            return "<invalid>", None, False
        if pos < 0 or pos >= table_sz:
            return "end()", None, gl["is_pair"]
        g_idx, bit_pos = divmod(pos, gl["bits"])
        if g_idx >= num_groups:
            return "end()", None, gl["is_pair"]
        try:
            grp_ptr, bm, nb = read_group_meta(gdb.selected_inferior(), fg_a + g_idx * gl["group_sizeof"], gl)
        except gdb.MemoryError:
            return "<unreadable>", None, gl["is_pair"]
        if not (bm & (1 << bit_pos)):
            return f"<empty bucket [{pos}]>", None, gl["is_pair"]
        cnt = popcount(bm)
        if (nb is not None and nb != cnt) or grp_ptr == 0 or grp_ptr == gl["sentinel"]:
            return "<invalid>", None, gl["is_pair"]
        offset = popcount(bm & ((1 << bit_pos) - 1))
        try:
            elem = gdb.Value(grp_ptr + offset * gl["elem_size"]).cast(gl["elem_ptr_t"]).dereference()
        except gdb.MemoryError:
            return "<unreadable>", None, gl["is_pair"]
        return None, elem, gl["is_pair"]

    class SmartPtrPrinter:
        def __init__(self, val):
            self.val = val

        def to_string(self):
            p = self.val["_p"]
            addr = int(p)
            if addr == 0:
                return "spp_sptr(nullptr)"
            try:
                cnt = int(p.dereference()["_cnt"])
                return f"spp_sptr(refs={cnt}, {p})"
            except (gdb.error, gdb.MemoryError):
                return f"spp_sptr({p})"

        def children(self):
            p = self.val["_p"]
            if int(p) == 0:
                return []
            try:
                return [("value", p.dereference())]
            except gdb.MemoryError:
                return []

    # -- Registration -------------------------------------------------------

    pp = gdb.printing.RegexpCollectionPrettyPrinter("spp")
    pp.add_printer("sparse_hash_map", r"^spp::sparse_hash_map<.*>$",
        lambda v: HashContainerPrinter(v, "spp::sparse_hash_map", True))
    pp.add_printer("sparse_hash_set", r"^spp::sparse_hash_set<.*>$",
        lambda v: HashContainerPrinter(v, "spp::sparse_hash_set", False))
    pp.add_printer("sparsetable", r"^spp::sparsetable<.*>$", SparsetablePrinter)
    pp.add_printer("sparsegroup", r"^spp::sparsegroup<.*>$", SparsegroupPrinter)
    pp.add_printer("Two_d_iterator", r"^spp::Two_d_(destructive_)?iterator<.*>$",
        lambda v: ElementPrinter(v, resolve_two_d_iter))
    pp.add_printer("table_iterator", r"^spp::(const_)?table_iterator<.*>$",
        lambda v: ElementPrinter(v, resolve_table_iter))
    pp.add_printer("spp_sptr", r"^spp_sptr<.*>$", SmartPtrPrinter)
    return pp


def register_printers(objfile=None):
    gdb.printing.register_pretty_printer(objfile, build_pretty_printer(), replace=True)


register_printers(gdb.current_objfile())
