// ----------------------------------------------------------------------
// Exception safety of insertion: when copying the value being inserted
// throws, the container must be left exactly as it was before the insert
// (same size, all previous entries findable with their values, no leak).
//
// Plain C++98, no test framework, so it builds with every supported
// standard. When built with -DSPP_ALLOC_SZ=1, every insert reallocates its
// group, so it also checks that a throw while relocating the existing items
// of a group leaves the container unchanged.
// ----------------------------------------------------------------------
#include <sparsepp/spp.h>

#include <cstdio>
#include <stdexcept>
#include <string>
#include <vector>

static int  g_failures   = 0;
static long g_live       = 0;     // number of Val objects alive
static bool g_armed      = false; // copying a "thrower" Val throws
static int  g_copies_ok  = -1;    // >= 0: copies of any Val allowed before one throws

#define CHECK(cond)                                                            \
    do {                                                                       \
        if (!(cond)) {                                                         \
            std::printf("%s:%d: CHECK failed: %s\n", __FILE__, __LINE__, #cond); \
            ++g_failures;                                                      \
        }                                                                      \
    } while (0)

// Tag 1 is declared relocatable below, so it exercises the realloc + memcpy
// path of sparsegroup. Tag 0 uses the allocate + copy path.
template <int Tag>
struct Val
{
    int  v;
    bool thrower; // copying this object throws when g_armed

    explicit Val(int x = 0, bool t = false) : v(x), thrower(t) { ++g_live; }

    Val(const Val& o) : v(o.v), thrower(false)
    {
        if (g_armed && o.thrower)
            throw std::runtime_error("copy of the inserted value");
        if (g_copies_ok == 0)
            throw std::runtime_error("copy of an existing value");
        if (g_copies_ok > 0)
            --g_copies_ok;
        ++g_live;
    }

    Val& operator=(const Val& o) { v = o.v; return *this; } // never throws
    ~Val() { --g_live; }
};

namespace spp_ {
template <> struct is_relocatable<Val<1> > : true_type {};
}

// all keys collide, so they share one probe chain
struct Collide
{
    size_t operator()(int) const { return 0; }
};

struct ArmGuard
{
    ArmGuard()  { g_armed = true; }
    ~ArmGuard() { g_armed = false; g_copies_ok = -1; }
};

template <class Map>
static void check_contents(const Map& m, const std::vector<int>& keys)
{
    CHECK(m.size() == keys.size());
    size_t n = 0;
    for (typename Map::const_iterator it = m.begin(); it != m.end(); ++it)
        ++n;
    CHECK(n == keys.size());
    for (size_t i = 0; i < keys.size(); ++i)
    {
        typename Map::const_iterator it = m.find(keys[i]);
        CHECK(it != m.end());
        if (it != m.end())
            CHECK(it->second.v == keys[i] * 10);
    }
}

// insert(const value_type&) of a value whose copy throws must not change the map
template <class Map>
static void failed_insert_of_const_value(const char* name)
{
    long live_before = g_live;
    {
        Map              m;
        std::vector<int> keys;
        for (int i = 0; i < 200; ++i)
        {
            typedef typename Map::value_type VT;
            typedef typename Map::mapped_type MT;
            VT bad(1000 + i, MT(0));
            bad.second.thrower = true; // set after construction: copies drop the flag
            {
                ArmGuard arm;
                try { m.insert(static_cast<const VT&>(bad)); CHECK(!"insert should have thrown"); }
                catch (const std::runtime_error&) {}
            }
            CHECK(m.count(1000 + i) == 0);
            check_contents(m, keys);

            const VT good(i, MT(i * 10));
            CHECK(m.insert(good).second);
            keys.push_back(i);
            if (i % 3 == 0)
            {
                // leave some erased slots behind for the next inserts to reuse
                CHECK(m.erase(keys[keys.size() / 2]) == 1);
                keys.erase(keys.begin() + (std::ptrdiff_t)(keys.size() / 2));
            }
        }
        check_contents(m, keys);
    }
    CHECK(g_live == live_before);
    std::printf("%-45s done\n", name);
}

// A failed insert into an erased slot must keep it "erased", or the entries
// further down the probe chain can no longer be found.
template <int Tag>
static void failed_insert_into_erased_slot()
{
    typedef spp::sparse_hash_map<int, Val<Tag>, Collide> Map;
    long live_before = g_live;
    {
        Map m;
        for (int i = 1; i <= 3; ++i)
            m.insert(typename Map::value_type(i, Val<Tag>(i * 10)));
        m.erase(1); // erased slot at the head of the probe chain

        typedef typename Map::value_type VT;
        VT bad(4, Val<Tag>(0));
        bad.second.thrower = true;
        {
            ArmGuard arm;
            try { m.insert(static_cast<const VT&>(bad)); CHECK(!"insert should have thrown"); }
            catch (const std::runtime_error&) {}
        }
        std::vector<int> keys;
        keys.push_back(2);
        keys.push_back(3);
        check_contents(m, keys);

        // the erased slot is still accounted for, and can be reused
        m.insert(typename Map::value_type(4, Val<Tag>(40)));
        keys.push_back(4);
        check_contents(m, keys);
    }
    CHECK(g_live == live_before);
    std::printf("failed_insert_into_erased_slot<%d>               done\n", Tag);
}

// range insert stops at the first throwing copy, keeping what was inserted before
static void failed_range_insert()
{
    typedef spp::sparse_hash_map<int, Val<0> > Map;
    long live_before = g_live;
    {
        std::vector<Map::value_type> src;
        for (int i = 0; i < 50; ++i)
            src.push_back(Map::value_type(i, Val<0>(i * 10)));
        src[30].second.thrower = true;

        Map m;
        {
            ArmGuard arm;
            const std::vector<Map::value_type>& csrc = src; // copy, do not move from src
            try { m.insert(csrc.begin(), csrc.end()); CHECK(!"insert should have thrown"); }
            catch (const std::runtime_error&) {}
        }
        std::vector<int> keys;
        for (int i = 0; i < 30; ++i)
            keys.push_back(i);
        check_contents(m, keys);
    }
    CHECK(g_live == live_before);
    std::printf("%-45s done\n", "failed_range_insert");
}

#if defined(SPP_ALLOC_SZ) && SPP_ALLOC_SZ == 1
// Each insert reallocates its group: make every copy in turn throw (the new
// value, or any of the existing items being relocated to the new group).
// reserve() up front, so no rehash happens while copies are failing.
static void failed_relocation()
{
    typedef spp::sparse_hash_map<int, Val<0> > Map;
    long live_before = g_live;
    {
        Map m;
        m.reserve(1000);
        std::vector<int> keys;
        for (int i = 0; i < 300; ++i)
        {
            const Map::value_type val(i, Val<0>(i * 10));
            for (int n = 0;; ++n)
            {
                g_copies_ok = n;
                bool ok     = true;
                try { m.insert(val); }
                catch (const std::runtime_error&) { ok = false; }
                g_copies_ok = -1;
                if (ok)
                    break;
                check_contents(m, keys);
            }
            keys.push_back(i);
            check_contents(m, keys);
        }
    }
    CHECK(g_live == live_before);
    std::printf("%-45s done\n", "failed_relocation");
}
#endif

int main()
{
    failed_insert_of_const_value<spp::sparse_hash_map<int, Val<0> > >(
        "failed_insert_of_const_value<Val<0>>");
    failed_insert_of_const_value<spp::sparse_hash_map<int, Val<1> > >(
        "failed_insert_of_const_value<Val<1>>");
    failed_insert_of_const_value<spp::sparse_hash_map<int, Val<0>, Collide> >(
        "failed_insert_of_const_value<Val<0>, Collide>");
    failed_insert_into_erased_slot<0>();
    failed_insert_into_erased_slot<1>();
    failed_range_insert();
#if defined(SPP_ALLOC_SZ) && SPP_ALLOC_SZ == 1
    failed_relocation();
#endif

    if (g_failures)
    {
        std::printf("%d check(s) failed\n", g_failures);
        return 1;
    }
    std::printf("all exception tests passed\n");
    return 0;
}
