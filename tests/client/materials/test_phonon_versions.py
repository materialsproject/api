"""Release versions of the phonon tables, without network access.

The S3 tables are local DeltaTables; `_get_delta_table` is pointed at them
through the rester's DeltaCatalog.
"""

import datetime

import pyarrow as pa
import pytest
from deltalake import write_deltalake
from emmet.core.arrow import arrowize
from emmet.core.phonon import PhononBSDOSTask

from mp_api.client.core.client import BaseRester
from mp_api.client.core.delta import DeltaCatalog
from mp_api.client.core.exceptions import MPRestError
from mp_api.client.routes.materials.phonon import PhononRester

# identifier -> releases it has; dfpt rows have no release
PHEASY = {"aaaaaaaa": ["v1.1", "v1.2"], "aaaaaaab": ["v1.1"], "aaaaaaac": ["v1.2"]}
DFPT = ["aaaaaaaa"]

PREFIX = "core/phonon"


def _rows() -> list[tuple[str, str, str | None]]:
    """(identifier, method, release): one row per calculation and release."""
    rows = [(i, "pheasy", v) for i, vs in PHEASY.items() for v in vs]
    return rows + [(i, "dfpt", None) for i in DFPT]


def write_tables(root) -> None:
    rows = _rows()
    common = {
        "identifier": [r[0] for r in rows],
        "phonon_method": [r[1] for r in rows],
        "version": [r[2] for r in rows],
    }
    # `payload` identifies the row a result came from
    payload = [f"{r[0]}/{r[1]}/{r[2] or 'none'}" for r in rows]
    partition = ["phonon_method", "version"]

    # The DOS and band structure tables have the fields of the model as columns.
    # `payload` stands in for the fields.
    write_deltalake(
        str(root / "dos"),
        pa.table({**common, "frequencies": [[1.0]] * len(rows), "payload": payload}),
        partition_by=partition,
    )
    write_deltalake(
        str(root / "bandstructures"),
        pa.table(
            {
                **common,
                "path_convention": ["hinuma"] * len(rows),
                "frequencies": [[[1.0]]] * len(rows),
                "payload": payload,
            }
        ),
        partition_by=[*partition, "path_convention"],
    )

    tasks = [
        {
            **{k: v[i] for k, v in common.items()},
            "last_updated": datetime.datetime(2026, 1, 1),
        }
        for i in range(len(rows))
    ]
    write_deltalake(
        str(root / "tasks"),
        pa.Table.from_pylist(tasks, schema=pa.schema(arrowize(PhononBSDOSTask))),
        partition_by=partition,
    )


@pytest.fixture
def rester(tmp_path, monkeypatch):
    """A `PhononRester` reading local phonon tables."""
    root = tmp_path / "phonon"
    write_tables(root)

    monkeypatch.setattr(
        BaseRester,
        "_get_heartbeat_info",
        staticmethod(lambda endpoint: ("2026.09.28", [])),
    )
    catalog = DeltaCatalog()

    def get_delta_table(
        self, bucket, prefix, connector="s3a", label=None, refresh=False
    ):
        path = root / prefix.rstrip("/").removeprefix(PREFIX + "/")
        label = label or f"{bucket}/{prefix}".replace("/", "_").replace("-", "_")
        return catalog.get_table(str(path), label, refresh=refresh)

    monkeypatch.setattr(BaseRester, "_get_delta_table", get_delta_table)
    return PhononRester(
        api_key="a" * 32,
        use_document_model=False,
        mute_progress_bars=True,
        local_dataset_cache=tmp_path / "cache",
        delta_catalog=catalog,
    )


def test_release_selection(rester):
    def dos(identifier, method, version=None):
        row = rester._fetch_dos(identifier, method, version)
        return row and row["payload"]

    assert rester._latest_version == "v1.2"
    assert dos("aaaaaaaa", "pheasy") == "aaaaaaaa/pheasy/v1.2"
    # the default never falls back to an older release: aaaaaaab only has v1.1
    assert dos("aaaaaaab", "pheasy") is None
    assert dos("aaaaaaac", "pheasy") == "aaaaaaac/pheasy/v1.2"
    # dfpt has no release: found by default, excluded by an explicit release
    assert dos("aaaaaaaa", "dfpt") == "aaaaaaaa/dfpt/none"
    assert dos("aaaaaaaa", "dfpt", "v1.2") is None
    assert dos("aaaaaaab", "pheasy", "1.1") == "aaaaaaab/pheasy/v1.1"


def test_band_structure_path_filter(rester):
    """`path_convention` is a partition column of the table."""
    for path_type in ("hinuma", "HINUMA", None):
        bs = rester._fetch_bandstructure("aaaaaaaa", "pheasy", path_type)
        assert bs["payload"] == "aaaaaaaa/pheasy/v1.2"
    assert rester._fetch_bandstructure("aaaaaaaa", "pheasy", "latimer_munro") is None


@pytest.mark.parametrize(
    "call, message",
    [
        (lambda r: r._fetch_dos("aaaaaaaa", "pheasy", "1.1; DROP"), "database version"),
        (lambda r: r._fetch_dos("aaaaaaaa", "pheasy'; DROP"), "phonon method"),
        (
            lambda r: r._fetch_bandstructure("aaaaaaaa", "pheasy", "hinuma' OR '1'='1"),
            "path type",
        ),
    ],
)
def test_inputs_are_validated_before_the_query(rester, call, message):
    with pytest.raises(MPRestError, match=f"Invalid .*{message}"):
        call(rester)


def test_full_download_has_every_release(rester):
    """Release `version` partitions are not read as database versions."""
    table = rester._query_resource(criteria={})["data"].pyarrow_dataset.to_table()
    rows = sorted(
        zip(
            table["identifier"].to_pylist(),
            table["phonon_method"].to_pylist(),
            table["version"].to_pylist(),
        ),
        key=lambda r: (r[0], r[1], r[2] or ""),
    )
    assert rows == sorted(_rows(), key=lambda r: (r[0], r[1], r[2] or ""))


def test_database_versions_are_not_listed_for_releases(rester):
    with pytest.raises(MPRestError, match="not partitioned by database version"):
        rester.available_db_versions()
