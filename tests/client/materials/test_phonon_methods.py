"""The phonon method of the material helpers. No network access.

The summary lookup (`phonon_IDs`) and the S3 reads are replaced, so these test
which calculation is read and the messages.
"""

import pytest
from emmet.core.band_theory import BSPathType

from mp_api.client.core.exceptions import MPRestError
from mp_api.client.routes.materials.phonon import PhononRester

PHEASY_ONLY = {"pheasy": ["aaahikjt"]}
DFPT_ONLY = {"dfpt": ["aaaaadfo"]}
BOTH = {"dfpt": ["aaaaaaft"], "pheasy": ["aaaeguxu"]}


class Calls:
    """What the fake S3 reads were asked for, and what they hold."""

    def __init__(self):
        self.fetched: list[tuple[str, str, str]] = []  # (kind, phonon id, method)
        self.missing: set[tuple[str, str, str]] = set()  # reads that find no row


@pytest.fixture
def make(monkeypatch):
    """Build a `PhononRester` for a material with the given `phonon_IDs`."""

    def build(phonon_ids, *, missing=()):
        calls = Calls()
        calls.missing = set(missing)

        rester = PhononRester(api_key="a" * 32, use_document_model=False)

        class FakeSummary:
            @staticmethod
            def search(material_ids, fields):
                return [{"material_id": material_ids, "phonon_IDs": phonon_ids}]

        monkeypatch.setattr(PhononRester, "summary_rester", FakeSummary())

        def fetch(kind):
            def fake(identifier, phonon_method, *args):
                calls.fetched.append((kind, identifier, phonon_method))
                if (kind, identifier, phonon_method) in calls.missing:
                    return None
                return {"kind": kind, "id": identifier, "method": phonon_method}

            return fake

        monkeypatch.setattr(rester, "_fetch_bandstructure", fetch("bs"))
        monkeypatch.setattr(rester, "_fetch_dos", fetch("dos"))
        monkeypatch.setattr(rester, "_fetch_forceconstants", fetch("fc"))
        return rester, calls

    return build


# --- the method --------------------------------------------------------------------


def test_default_method_is_pheasy(make):
    rester, calls = make(BOTH)
    assert rester.get_dos_from_material_id("mp-x")["id"] == "aaaeguxu"
    assert rester.get_bandstructure_from_material_id("mp-x")["method"] == "pheasy"
    assert {m for *_, m in calls.fetched} == {"pheasy"}


def test_dfpt_only_material_needs_the_method(make):
    rester, calls = make(DFPT_ONLY)
    with pytest.raises(MPRestError) as excinfo:
        rester.get_dos_from_material_id("mp-x")
    assert "No pheasy phonon data for mp-x" in str(excinfo.value)
    assert 'phonon_method="dfpt"' in str(excinfo.value)
    assert calls.fetched == []
    assert rester.get_dos_from_material_id("mp-x", "dfpt")["id"] == "aaaaadfo"


def test_a_missing_row_is_not_replaced_by_another_method(make):
    rester, calls = make(BOTH, missing={("dos", "aaaeguxu", "pheasy")})
    with pytest.raises(
        MPRestError, match=r"No phonon DOS found for mp-x \(pheasy aaaeguxu\)"
    ):
        rester.get_dos_from_material_id("mp-x")
    assert [m for *_, m in calls.fetched] == ["pheasy"]


def test_invalid_method(make):
    rester, calls = make(BOTH)
    with pytest.raises(MPRestError, match="Invalid phonon method"):
        rester.get_dos_from_material_id("mp-x", "other")
    assert calls.fetched == []


# --- path types ------------------------------------------------------------------


@pytest.mark.parametrize("path_type", ["hinuma", BSPathType.latimer_munro])
def test_dfpt_has_only_one_path_type(make, path_type):
    rester, calls = make(BOTH)
    with pytest.raises(MPRestError, match="only available with path_type"):
        rester.get_bandstructure_from_material_id("mp-x", "dfpt", path_type=path_type)
    assert calls.fetched == []


def test_pheasy_has_every_path_type(make):
    rester, _ = make(BOTH)
    bs = rester.get_bandstructure_from_material_id("mp-x", path_type="hinuma")
    assert bs["method"] == "pheasy"


# --- materials without usable data -----------------------------------------------


@pytest.mark.parametrize("phonon_ids", [None, {}, {"dfpt": [], "pheasy": []}])
def test_material_without_phonon_data(make, phonon_ids):
    """Used to raise TypeError for `None`."""
    rester, calls = make(phonon_ids)
    with pytest.raises(MPRestError, match="No phonon data found for material ID mp-x"):
        rester.get_dos_from_material_id("mp-x")
    with pytest.raises(MPRestError, match="No phonon data found for material ID mp-x"):
        rester.get_bandstructure_from_material_id("mp-x", "dfpt")
    assert calls.fetched == []


def test_unknown_material(monkeypatch):
    rester = PhononRester(api_key="a" * 32, use_document_model=False)

    class Empty:
        @staticmethod
        def search(material_ids, fields):
            return []

    monkeypatch.setattr(PhononRester, "summary_rester", Empty())
    with pytest.raises(MPRestError, match="No phonon data found for material ID mp-0"):
        rester.get_dos_from_material_id("mp-0")


# --- force constants -------------------------------------------------------------


def test_force_constants_from_dfpt_fail_before_any_lookup(make):
    rester, calls = make(BOTH)
    with pytest.raises(MPRestError) as excinfo:
        rester.get_forceconstants_from_material_id("mp-x", "dfpt")
    assert "no force constants" in str(excinfo.value)
    assert 'phonon_method="pheasy"' in str(excinfo.value)
    assert calls.fetched == []


def test_force_constants_come_from_pheasy(make):
    rester, _ = make(BOTH)
    assert rester.get_forceconstants_from_material_id("mp-x")["id"] == "aaaeguxu"


# --- thermo quantities -----------------------------------------------------------


def test_thermo_quantities_resolve_the_method(make, monkeypatch):
    rester, calls = make(PHEASY_ONLY)
    seen = {}

    def fake_search(identifiers, phonon_method, version=None):
        seen.update(identifiers=identifiers, phonon_method=phonon_method)
        return [{"identifier": identifiers}]

    class FakeDoc:
        def __init__(self, **kwargs):
            seen["doc"] = kwargs

        def compute_thermo_quantities(self, temps, normalization):
            seen["normalization"] = normalization
            return {
                "temps": temps,
                "internal_energy": [2000.0] * len(temps),
                "free_energy": [None] + [-1000.0] * (len(temps) - 1),
            }

    monkeypatch.setattr(rester, "search", fake_search)
    monkeypatch.setattr("mp_api.client.routes.materials.phonon.PhononBSDOSDoc", FakeDoc)

    quantities = rester.compute_thermo_quantities(material_id="mp-x")
    temps = quantities["temps"]
    assert temps[0] == 0 and temps[-1] == 1000 and len(temps) == 101
    # per mole of atoms, energies in kJ/mol
    assert seen["normalization"] == "atoms"
    assert quantities["internal_energy"][0] == 2.0
    assert quantities["free_energy"][:2] == [None, -1.0]
    assert seen["identifiers"] == "aaahikjt"
    assert seen["phonon_method"] == "pheasy"
    assert rester.use_document_model is False  # restored


# --- MPRester shortcuts ----------------------------------------------------------


@pytest.fixture
def mpr(monkeypatch):
    from mp_api.client import MPRester
    from mp_api.client.core.client import _Rester

    monkeypatch.setattr(
        _Rester, "_get_heartbeat_info", staticmethod(lambda ep: ("2026.04.13", []))
    )
    monkeypatch.setattr(MPRester, "get_emmet_version", staticmethod(lambda ep: None))
    return MPRester(api_key="a" * 32)


def test_mprester_shortcuts_pass_everything_through(mpr, monkeypatch):
    seen = {}

    def bs(self, material_id, phonon_method="x", path_type=None, version=None):
        seen["bs"] = (material_id, phonon_method, path_type, version)
        return "bs"

    def dos(self, material_id, phonon_method="x", version=None):
        seen["dos"] = (material_id, phonon_method, version)
        return "dos"

    monkeypatch.setattr(PhononRester, "get_bandstructure_from_material_id", bs)
    monkeypatch.setattr(PhononRester, "get_dos_from_material_id", dos)

    assert mpr.get_phonon_bandstructure_by_material_id("mp-x") == "bs"
    assert seen["bs"] == ("mp-x", "pheasy", BSPathType.setyawan_curtarolo, None)
    mpr.get_phonon_bandstructure_by_material_id("mp-x", "dfpt", "hinuma")
    assert seen["bs"] == ("mp-x", "dfpt", "hinuma", None)
    mpr.get_phonon_bandstructure_by_material_id("mp-x", version="v1.1")
    assert seen["bs"][3] == "v1.1"

    assert mpr.get_phonon_dos_by_material_id("mp-x") == "dos"
    assert seen["dos"] == ("mp-x", "pheasy", None)
    mpr.get_phonon_dos_by_material_id("mp-x", phonon_method="pheasy")
    assert seen["dos"] == ("mp-x", "pheasy", None)
    mpr.get_phonon_dos_by_material_id("mp-x", version="v1.2")
    assert seen["dos"] == ("mp-x", "pheasy", "v1.2")
