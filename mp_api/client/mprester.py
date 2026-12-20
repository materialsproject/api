from __future__ import annotations

import itertools
import json
import logging
import os
import re
import warnings
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import cache, lru_cache
from typing import TYPE_CHECKING
from urllib.parse import urlencode

from emmet.core.band_theory import BSPathType
from emmet.core.mpid import MPID, AlphaID
from emmet.core.types.enums import ThermoType
from emmet.core.types.pymatgen_types.computed_entries_adapter import (
    ComputedStructureEntryType,
)
from emmet.core.vasp.calc_types import CalcType
from packaging import version
from pydantic import BaseModel, TypeAdapter
from pymatgen.analysis.phase_diagram import PhaseDiagram
from pymatgen.analysis.pourbaix_diagram import IonEntry
from pymatgen.core import Composition, Element, Structure
from pymatgen.core.ion import Ion
from pymatgen.entries.computed_entries import ComputedStructureEntry
from pymatgen.io.vasp import Chgcar
from pymatgen.symmetry.analyzer import SpacegroupAnalyzer
from requests import Session, get

from mp_api.client.core._display import (
    DatabaseVersions,
    mp_deprecation,
    mp_warning,
    print_notice,
    status,
)
from mp_api.client.core._display import quiet as set_quiet
from mp_api.client.core._entries import (
    apply_corrections,
    get_conventional_cell_entry,
    mixing_scheme_class,
    rescale_to_conventional,
)
from mp_api.client.core._external import in_current_context
from mp_api.client.core._oxygen_evolution import OxygenEvolution
from mp_api.client.core.client import (
    LATEST_DB_VERSION,
    S3_COLLECTION_NAMES,
    STATIC_COLLECTIONS,
    BaseRester,
    _Rester,
)
from mp_api.client.core.exceptions import (
    MPRestError,
    _emit_status_warning,
)
from mp_api.client.core.settings import (
    DEFAULT_THERMOTYPE,
    DEFAULT_THERMOTYPE_CRITERIA,
    MAPI_CLIENT_SETTINGS,
)
from mp_api.client.core.utils import LazyImport, load_json, validate_ids
from mp_api.client.routes import GENERIC_RESTERS
from mp_api.client.routes.materials import MATERIALS_RESTERS
from mp_api.client.routes.molecules import MOLECULES_RESTERS

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence
    from typing import Any, Literal

    import numpy as np
    from emmet.core.phonon import PhononBS, PhononDOS
    from emmet.core.tasks import CoreTaskDoc
    from packaging.version import Version
    from pymatgen.analysis.phase_diagram import PDEntry
    from pymatgen.analysis.pourbaix_diagram import PourbaixEntry
    from pymatgen.electronic_structure.dos import Dos
    from pymatgen.entries.compatibility import Compatibility
    from pymatgen.entries.computed_entries import (
        ComputedEntry,
        GibbsComputedStructureEntry,
    )
    from pymatgen.util.typing import SpeciesLike

    from mp_api.client.core.client import QueryBuilderWithCache
    from mp_api.client.core.delta import DeltaCatalog
    from mp_api.client.core.schemas import _DictLikeAccess


RESTER_LAYOUT = {
    "molecules/core": LazyImport(
        "mp_api.client.routes.molecules.molecules.MoleculeRester"
    ),
    "materials/core": LazyImport(
        "mp_api.client.routes.materials.materials.MaterialsRester"
    ),
    **{f"materials/{k}": v for k, v in MATERIALS_RESTERS.items() if k not in {"doi"}},
    **{f"molecules/{k}": v for k, v in MOLECULES_RESTERS.items()},
}
GENERIC_RESTERS = {
    "doi": MATERIALS_RESTERS["doi"],
    **GENERIC_RESTERS,
}

# Routes whose S3 data isn't partitioned by database version, or that have
# no S3 dataset at all (besides STATIC_COLLECTIONS)
_UNVERSIONED_ROUTES = {"tasks", "similarity", "doi", "phonon"}

TOP_LEVEL_RESTERS = [
    "molecules/core",
    "materials/core",
    "_general_store",
    "_messages",
    "_user_settings",
    "doi",
]


def _all_subchemsyses(elements: Iterable[str]) -> list[str]:
    """Every chemical (sub)system spanned by `elements`, as sorted dash-joined strings."""
    element_set = set(elements)
    return [
        "-".join(sorted(els))
        for n in range(1, len(element_set) + 1)
        for els in itertools.combinations(element_set, n)
    ]


def _classify_chemsys_formula_ids(values: list[str]) -> dict[str, list[str]]:
    """Sort `get_entries` inputs into chemical systems, formulas and IDs.

    - chemical system: element symbols or "*" joined by "-" ("Li-Fe-O", "Si-*")
    - formula: no "-", and a valid composition once "*" are removed ("Fe2O3", "Si*")
    - anything else is taken to be an ID, validated later

    Returns:
        dict : {"chemsys": [...], "formula": [...], "material_ids": [...]},
            leaving out kinds with no values, in that order
    """
    by_kind: dict[str, list[str]] = {"chemsys": [], "formula": [], "material_ids": []}
    for value in values:
        text = value.strip() if isinstance(value, str) else value
        if not isinstance(text, str) or not text:
            by_kind["material_ids"].append(value)
            continue
        parts = text.split("-")
        if len(parts) > 1 and all(
            part == "*" or Element.is_valid_symbol(part) for part in parts
        ):
            by_kind["chemsys"].append(text)
            continue
        if len(parts) == 1 and text.replace("*", ""):
            try:
                Composition(text.replace("*", ""))
            except Exception:
                pass
            else:
                by_kind["formula"].append(text)
                continue
        by_kind["material_ids"].append(value)
    return {kind: found for kind, found in by_kind.items() if found}


class MPRester(_Rester):
    """Access the new Materials Project API."""

    def __init__(
        self,
        api_key: str | None = None,
        endpoint: str | None = None,
        include_user_agent: bool = True,
        use_document_model: bool = True,
        session: Session | None = None,
        headers: dict | None = None,
        mute_progress_bars: bool = MAPI_CLIENT_SETTINGS.MUTE_PROGRESS_BARS,
        db_version: str | None = None,
        local_dataset_cache: (
            str | os.PathLike
        ) = MAPI_CLIENT_SETTINGS.LOCAL_DATASET_CACHE,
        force_renew: bool = False,
        query_builder: QueryBuilderWithCache | None = None,
        delta_catalog: DeltaCatalog | None = None,
        notify_db_version: bool = False,
        quiet: bool | None = None,
        **kwargs,
    ):
        """Initialize the MPRester.

        Arguments:
            api_key (str): A String API key for accessing the MaterialsProject
                REST interface. Please obtain your API key at
                https://next-gen.materialsproject.org/api. If this is None,
                the code will check if there is a "MP_API_KEY" setting.
                If so, it will use that environment variable. This makes
                easier for heavy users to simply add this environment variable to
                their setups and MPRester can then be called without any arguments.
            endpoint (str): URL of endpoint to access the MaterialsProject REST
                interface. Defaults to the standard Materials Project REST
                address at "https://api.materialsproject.org", but
                can be changed to other URLs implementing a similar interface.
            include_user_agent (bool): If True, will include a user agent with the
                HTTP request including information on pymatgen and system version
                making the API request. This helps MP support pymatgen users, and
                is similar to what most web browsers send with each page request.
                Set to False to disable the user agent.
            use_document_model: If False, skip the creating the document model and return data
                as a dictionary. This can be simpler to work with but bypasses data validation
                and will not give auto-complete for available fields.
            session: Session object to use. By default (None), the client will create one.
            headers: Custom headers for localhost connections.
            mute_progress_bars:  Whether to mute progress bars.
            db_version (str) : Database version to use for data read from S3 (full dataset
                downloads, phase diagrams), e.g. "2026.04.13". Defaults to the version
                currently served by the API. REST queries always use the current database.
                See `available_db_versions()` on a rester for the versions available.
            local_dataset_cache: Target directory for downloading full datasets. Defaults
                to "mp_datasets" in the user's home directory
            force_renew: Option to overwrite existing local dataset
            query_builder : DEPRECATED, use `delta_catalog`. Instance of QueryBuilderWithCache
                whose catalog is used for querying delta tables.
                NOTE: Must be a QueryBuilderWithCache, a deltalake.QueryBuilder will be ignored.
            delta_catalog : Instance of DeltaCatalog to use for querying delta tables.
                Share one instance across MPRester instances (e.g. one per web-server
                worker) to reuse loaded table snapshots. If None, one is created and
                shared by all resters under this MPRester.
            notify_db_version (bool): If True, the current MP database version is
                printed (to stderr) on instantiation and recorded locally in
                ~/.mprester.log.yaml. If it changed since the last recorded version, this
                is highlighted and an MPRestWarning is also emitted. These local logs are not sent to
                materialsproject.org and are not associated with your API key, so be
                aware that a notification may not be presented if you run MPRester
                from multiple computing environments.
            quiet (bool or None): If True, silence all client output for the whole
                process: log messages, progress bars, notices and MPRestWarnings, see
                `mp_api.client.quiet()`. False or None leave the current setting
                (`MPRESTER_QUIET`, or an earlier `quiet()` call) unchanged.
            **kwargs: access to legacy kwargs that may be in the process of being deprecated
        """
        if quiet:
            # Before anything else, so nothing is printed while connecting
            set_quiet(True)
        super().__init__(
            api_key=api_key,
            endpoint=endpoint,
            include_user_agent=include_user_agent,
            use_document_model=use_document_model,
            session=session,
            headers=headers,
            mute_progress_bars=mute_progress_bars,
            db_version=db_version,
            local_dataset_cache=local_dataset_cache,
            force_renew=force_renew,
            query_builder=query_builder,
            delta_catalog=delta_catalog,
            **kwargs,
        )

        self._contribs = None
        self._contribs_kwargs = {
            k: kwargs[k]
            for k in (
                "host",
                "project",
            )
            if k in kwargs
        }

        self._deprecated_attributes = [
            "eos",
            "similarity",
            "tasks",
            "xas",
            "fermi",
            "grain_boundaries",
            "substrates",
            "surface_properties",
            "phonon",
            "elasticity",
            "thermo",
            "dielectric",
            "piezoelectric",
            "magnetism",
            "summary",
            "robocrys",
            "synthesis",
            "insertion_electrodes",
            "electronic_structure",
            "electronic_structure_bandstructure",
            "electronic_structure_dos",
            "oxidation_states",
            "provenance",
            "bonds",
            "alloys",
            "absorption",
            "chemenv",
        ]

        # Check if emmet version of server is compatible
        if (emmet_version := MPRester.get_emmet_version(self.endpoint)) and (
            version.parse(emmet_version.base_version)
            < version.parse(MAPI_CLIENT_SETTINGS.MIN_EMMET_VERSION)
        ):
            logger.warning(
                "The installed version of the mp-api client may not be compatible with the API server. "
                "Please install a previous version if any problems occur."
            )

        current_db_version = self._get_heartbeat_info(self.endpoint)[0]
        # The version the REST API serves, may differ from self.db_version
        self.current_db_version: str = current_db_version
        rest_note = "REST queries use the " + (
            f"current version, {current_db_version}."
            if current_db_version
            else "current version."
        )
        if not self.db_version:
            self.db_version = current_db_version
        elif self.db_version == LATEST_DB_VERSION:
            logger.warning(
                "Using the newest database version on S3 for each dataset (full "
                f"dataset downloads, phase diagrams), which may be ahead of the API. {rest_note}"
            )
        elif self.db_version != current_db_version:
            logger.warning(
                f"Using database version {self.db_version} for data read from S3 "
                f"(full dataset downloads, phase diagrams). {rest_note}"
            )

        if notify_db_version:
            self._db_version_check()

        # Dynamically set rester attributes.
        # First, materials and molecules top level resters are set.
        # Nested rested are then setup to be loaded dynamically with custom __getattr__ functions.
        self._all_resters = list(RESTER_LAYOUT.values())

        # Instantiate top level core molecules, materials, and DOI resters, as well
        # as the sunder resters to allow the web server to work.
        for rest_name, lazy_rester in (RESTER_LAYOUT | GENERIC_RESTERS).items():
            if rest_name in TOP_LEVEL_RESTERS:
                setattr(
                    self,
                    rest_name.split("/")[0],
                    lazy_rester(
                        api_key=self.api_key,
                        endpoint=self.endpoint,
                        include_user_agent=self.include_user_agent,
                        session=self.session,
                        use_document_model=self.use_document_model,
                        headers=self.headers,
                        mute_progress_bars=self.mute_progress_bars,
                        db_version=self.db_version,
                        local_dataset_cache=self.local_dataset_cache,
                        force_renew=self.force_renew,
                        delta_catalog=self.delta_catalog,
                    ),
                )

    @property
    def contribs(self):
        """Create an instance of the MP ContribsClient.

        NB: The following args are taken from `MPRester`:
            - api_key
            - headers
            - session
            - use_document_model
            - mute_progress_bars

        Raises:
            ImportError: if the optional MPContribs dependencies aren't installed.
            MPRestError: if the client can't be created, e.g. the server is
                unreachable. Nothing is cached, so a later access retries.
        """
        if self._contribs is None:
            try:
                from mp_api.client.contribs.client import ContribsClient
            except ImportError as error:
                raise ImportError(
                    "The MPContribs client needs optional dependencies: run "
                    "`pip install 'mp-api[contribs]'`. It provides user-contributed "
                    "data, also used by e.g. `get_pourbaix_entries` and "
                    "`get_cohesive_energy`."
                ) from error

            try:
                self._contribs = ContribsClient(
                    api_key=self.api_key,
                    headers=self.headers,
                    session=self.session,
                    use_document_model=self.use_document_model,
                    mute_progress_bars=self.mute_progress_bars,
                    **self._contribs_kwargs,
                )
            except Exception as error:
                raise MPRestError(
                    f"Problem loading the MPContribs client: {error}"
                ) from error
        return self._contribs

    def __getattr__(self, attr):
        if attr in self._deprecated_attributes:
            mp_deprecation(
                f"Accessing {attr} data through MPRester.{attr} is deprecated. "
                f"Please use MPRester.materials.{attr} instead.",
                stacklevel=2,
            )
            return getattr(super().__getattribute__("materials"), attr)
        else:
            raise AttributeError(
                f"{self.__class__.__name__!r} object has no attribute {attr!r}"
            )

    def __dir__(self):
        return (
            dir(MPRester)
            + self._deprecated_attributes
            + [r.split("/", 1)[0] for r in TOP_LEVEL_RESTERS if not r.startswith("_")]
        )

    def __repr__(self) -> str:
        if self.db_version == LATEST_DB_VERSION:
            return "MPRester(latest)"
        return f"MPRester({'v' + self.db_version if self.db_version else 'unknown version'})"

    def _versioned_resters(self) -> dict[str, BaseRester]:
        """Delta-backed resters, keyed by route (e.g. "summary"), not yet checked for versions."""
        resters: dict[str, BaseRester] = {}
        for parent in ("materials", "molecules"):
            core = getattr(self, parent)
            for route, lazy in core.sub_resters.items():
                # Only collections/... datasets are partitioned by version. Tasks
                # and static collections are skipped without loading their (large)
                # logs, and checked by name first so their modules aren't
                # imported (some are slow to import).
                name = S3_COLLECTION_NAMES.get(
                    f"{parent}/{route}", route.replace("_", "-")
                )
                if (
                    route in resters
                    or route in _UNVERSIONED_ROUTES
                    or name in STATIC_COLLECTIONS
                    or not getattr(lazy, "delta_backed", False)
                ):
                    continue
                rester = getattr(core, route)._obj
                if rester._s3_location()[2].startswith("collections/"):
                    resters[route] = rester
        return resters

    def available_db_versions(
        self, collection: str | None = None
    ) -> DatabaseVersions | list[str]:
        """Database versions available for full dataset downloads on S3.

        Read from the DeltaTable logs, no data is downloaded. Pass any of these
        as `db_version` to a rester's `search()` (with no filters) or to
        `MPRester(db_version=...)`.

        Args:
            collection (str or None) : a single collection, e.g. "summary" or
                "materials/summary". If None, every collection that is
                partitioned by database version is listed; tables are loaded in
                parallel, with a status line while that runs.

        Returns:
            list of str for one collection, e.g. ["2026.04.13", "2026.09.28"],
            otherwise a dict of collection to list of str, which displays as a
            table in a REPL or notebook. Collections that couldn't be loaded, or
            have a single version, are left out.

        Raises:
            MPRestError: if `collection` is unknown or has a single version.
        """
        resters = self._versioned_resters()
        if collection is not None:
            route = collection.split("/", 1)[-1].replace("-", "_")
            if route not in resters:
                raise MPRestError(
                    f"Unknown collection {collection!r}, expected one of: "
                    f"{', '.join(sorted(resters))}."
                )
            return resters[route].available_db_versions()

        def _list(route: str) -> tuple[str, list[str] | None]:
            try:
                return route, resters[route].available_db_versions()
            except Exception as exc:
                logger.debug(f"No database versions for {route}: {exc}")
                return route, None

        with (
            status(
                f"Fetching available database versions for {len(resters)} datasets...",
                enabled=not self.mute_progress_bars,
            ),
            ThreadPoolExecutor(max_workers=min(8, len(resters) or 1)) as pool,
        ):
            found = list(pool.map(in_current_context(_list), sorted(resters)))
        return DatabaseVersions(
            {route: versions for route, versions in found if versions},
            current=self.current_db_version,
        )

    def get_task_ids_associated_with_material_id(
        self, material_id: str, calc_types: list[CalcType] | None = None
    ) -> list[str]:
        """Get Task ID values associated with a specific Material ID.

        Args:
            material_id (str): Material ID
            calc_types ([CalcType]): If specified, will restrict to a certain task type, e.g. [CalcType.GGA_STATIC]

        Returns:
            ([str]): List of Task ID values.
        """
        tasks = self.materials.search(material_ids=material_id, fields=["calc_types"])

        if not tasks:
            return []

        calculations = tasks[0]["calc_types"]

        if calc_types:
            return [
                task
                for task, calc_type in calculations.items()
                if calc_type in calc_types
            ]
        return list(calculations.keys())

    def get_structure_by_material_id(
        self, material_id: str, final: bool = True, conventional_unit_cell: bool = False
    ) -> Structure | list[Structure]:
        """Get a Structure corresponding to a material_id.

        Args:
            material_id (str): Materials Project material_id (a string,
                e.g., mp-1234).
            final (bool): Whether to get the final structure, or the list of initial
                (pre-relaxation) structures. Defaults to True.
            conventional_unit_cell (bool): Whether to get the standard
                conventional unit cell for the final or list of initial structures.

        Returns:
            Structure object or list of Structure objects.
        """
        structure_data = self.materials.get_structure_by_material_id(
            material_id=material_id, final=final
        )

        if conventional_unit_cell and structure_data:
            if final:
                structure_data = SpacegroupAnalyzer(
                    structure_data
                ).get_conventional_standard_structure()
            else:
                structure_data = [
                    SpacegroupAnalyzer(structure).get_conventional_standard_structure()
                    for structure in structure_data
                ]

        return structure_data

    def get_database_version(self) -> str | None:
        """DEPRECATED: use `self.db_version` instead.

        The Materials Project database is periodically updated and has a
        database version associated with it. When the database is updated,
        consolidated data (information about "a material") may and does
        change, while calculation data about a specific calculation task
        remains unchanged and available for querying via its task_id.

        The database version is set as a date in the format YYYY_MM_DD,
        where "_DD" may be optional. An additional numerical suffix
        might be added if multiple releases happen on the same day.

        Returns: database version as a string if accessible, None otherwise
        """
        mp_deprecation(
            "`get_database_version` has been deprecated in favor of "
            "MPRester().db_version.",
            stacklevel=2,
        )
        return self.db_version

    @staticmethod
    @cache
    def get_emmet_version(endpoint) -> Version | None:
        """Get the latest version emmet-core and emmet-api used in the
        current API service.

        Returns: version as a string
        """
        get_resp = get(url=endpoint + "heartbeat")

        if get_resp.status_code == 403:
            _emit_status_warning()
            return None

        response = get_resp.json()
        if error := response.get("error", None):
            raise MPRestError(error)

        return version.parse(response["version"])

    def get_material_id_from_task_id(self, task_id: str) -> str | None:
        """Returns the current material_id from a given task_id. The
        material_id should rarely change, and is usually chosen from
        among the smallest numerical id from the group of task_ids for
        that material. However, in some circumstances it might change,
        and this method is useful for finding the new material_id.

        Args:
            task_id (str): A task id.

        Returns:
            material_id (MPID)
        """
        docs = self.materials.search(task_ids=[task_id], fields=["material_id"])
        if len(docs) == 1:  # pragma: no cover
            return str(docs[0].material_id)  # type: ignore
        elif len(docs) > 1:  # pragma: no cover
            raise ValueError(
                f"Multiple documents return for {task_id}, this should not happen, please report it!"
            )
        logger.warning(
            f"No material found containing task {task_id}. "
            "Please report it if you suspect a task has gone missing."
        )
        return None

    def get_material_id_references(self, material_id: str) -> list[str]:
        """Returns all references for a material id.

        Args:
            material_id (str): A material id.

        Returns:
            List of BibTeX references ([str])
        """
        docs = self.materials.provenance.search(material_ids=material_id)
        return docs[0]["references"] if docs else []

    def get_material_ids(
        self,
        chemsys_formula: str | list[str],
    ) -> list[MPID]:
        """Get all materials ids for a formula or chemsys.

        Args:
            chemsys_formula (str | list[str]): A chemical system, list of chemical systems
            (e.g., Li-Fe-O, Si-*, [Si-O, Li-Fe-P]), or single formula (e.g., Fe2O3, Si*).

        Returns:
            List of all materials ids ([MPID])
        """
        inp_k = "formula"
        if isinstance(chemsys_formula, list) or (
            isinstance(chemsys_formula, str) and "-" in chemsys_formula
        ):
            inp_k = "chemsys"

        return sorted(
            doc["material_id"]
            for doc in self.materials.search(
                **{inp_k: chemsys_formula},
                all_fields=False,
                fields=["material_id"],
            )
        )

    def get_structures(
        self, chemsys_formula: str | list[str], final=True
    ) -> list[Structure]:
        """Get a list of Structures corresponding to a chemical system or formula.

        Args:
            chemsys_formula (str | list[str]): A chemical system, list of chemical systems
                (e.g., Li-Fe-O, Si-*, [Si-O, Li-Fe-P]), or single formula (e.g., Fe2O3, Si*).
            final (bool): Whether to get the final structure, or the list of initial
                (pre-relaxation) structures. Defaults to True.

        Returns:
            List of Structure objects. ([Structure])
        """
        if isinstance(chemsys_formula, list) or (
            isinstance(chemsys_formula, str) and "-" in chemsys_formula
        ):
            input_params = {"chemsys": chemsys_formula}
        else:
            input_params = {"formula": chemsys_formula}

        if final:
            docs = self.materials.search(
                **input_params,  # type: ignore
                all_fields=False,
                fields=["structure"],
            )

            return [doc["structure"] for doc in docs]
        else:
            structures = []

            for doc in self.materials.search(
                **input_params,  # type: ignore
                all_fields=False,
                fields=["initial_structures"],
            ):
                structures.extend(doc["initial_structures"])

            return structures

    def find_structure(
        self,
        filename_or_structure: str | Structure,
        ltol: float = MAPI_CLIENT_SETTINGS.LTOL,
        stol: float = MAPI_CLIENT_SETTINGS.STOL,
        angle_tol: float = MAPI_CLIENT_SETTINGS.ANGLE_TOL,
        allow_multiple_results: bool = False,
    ) -> list[str] | str:
        """Finds matching structures from the Materials Project database.

        Multiple results may be returned of "similar" structures based on
        distance using the pymatgen StructureMatcher algorithm, however only
        a single result should match with the same spacegroup, calculated to the
        default tolerances.

        Args:
            filename_or_structure: filename or Structure object
            ltol: fractional length tolerance
            stol: site tolerance
            angle_tol: angle tolerance in degrees
            allow_multiple_results: changes return type for either
            a single material_id or list of material_ids
        Returns:
            A matching material_id if one is found or list of results if allow_multiple_results
            is True
        Raises:
            MPRestError
        """
        return self.materials.find_structure(
            filename_or_structure,
            ltol=ltol,
            stol=stol,
            angle_tol=angle_tol,
            allow_multiple_results=allow_multiple_results,
        )

    def get_entries(
        self,
        chemsys_formula_mpids: str | list[str],
        compatible_only: bool = True,
        property_data: list[str] | None = None,
        conventional_unit_cell: bool = False,
        additional_criteria: dict | None = None,
        **kwargs,
    ) -> list[ComputedStructureEntry]:
        """Get a list of ComputedStructureEntry from a chemical system, or formula, or MPID.

        This returns a list of ComputedStructureEntry with final structures for all thermo types
        represented in the database. Each type corresponds to a different mixing scheme
        (i.e. GGA/GGA+U, GGA/GGA+U/R2SCAN, R2SCAN).

        Entries from different thermo types can share an ``entry_id`` and differ only
        in their energy adjustments: e.g. the R2SCAN and GGA/GGA+U/R2SCAN entries of a
        material are the same r2SCAN calculation, the latter with the mixing correction
        applied. To get the entries of a single thermo type, pass it in
        ``additional_criteria``, e.g. ``{"thermo_types": ["GGA_GGA+U_R2SCAN"]}``.

        Args:
            chemsys_formula_mpids (str | list[str]): A chemical system, list of chemical systems
                (e.g., Li-Fe-O, Si-*, [Si-O, Li-Fe-P]), formula, list of formulas
                (e.g., Fe2O3, Si*, [SiO2, BiFeO3]), Materials Project ID, or list of Materials
                Project IDs (e.g., mp-22526, [mp-22526, mp-149]). A list may mix these
                kinds (e.g., [Li-O, Fe2O3, mp-149]): each kind is queried separately and
                the entries are combined. Invalid IDs are skipped with a warning.
            compatible_only (bool): Whether to return only "compatible"
                entries. Compatible entries are entries that have been
                processed using the MaterialsProject2020Compatibility class,
                which performs adjustments to allow mixing of GGA and GGA+U
                calculations for more accurate phase diagrams and reaction
                energies. This data is obtained from the core "thermo" API endpoint.
            property_data (list): Specify additional properties to include in
                entry.data. If None, only default data is included. Should be a subset of
                input parameters in the 'MPRester.thermo.available_fields' list.
            conventional_unit_cell (bool): Whether to get the standard
                conventional unit cell
            additional_criteria (dict): Any additional criteria to pass. The keys and values should
                correspond to proper function inputs to `MPRester.thermo.search`. For instance,
                if you are only interested in entries on the convex hull, you could pass
                {"energy_above_hull": (0.0, 0.0)} or {"is_stable": True}.
            kwargs: Used here only to gracefully handle deprecated arguments. All kwargs are ignored.

        Returns:
            List ComputedStructureEntry objects.
        """
        if kwargs.pop("inc_structure", None) is not None:
            mp_deprecation(
                "The `inc_structure` argument is deprecated as final structures "
                "are always included in all returned ComputedStructureEntry objects.",
                stacklevel=2,
            )

        if isinstance(chemsys_formula_mpids, str):
            chemsys_formula_mpids = [chemsys_formula_mpids]

        by_kind = _classify_chemsys_formula_ids(chemsys_formula_mpids)
        if by_kind.get("material_ids"):  # report invalid IDs here, before any query
            by_kind["material_ids"] = validate_ids(by_kind["material_ids"])

        entries: set[ComputedStructureEntry] = set()

        fields = (
            ["entries", "thermo_type"]
            if not property_data
            else ["entries", "thermo_type"] + property_data
        )

        # One query per kind of input (a query matches all of its filters)
        docs = [
            doc
            for kind, values in by_kind.items()
            for doc in self.materials.thermo.search(
                **{kind: values, **(additional_criteria or {})},  # type: ignore[arg-type]
                all_fields=False,
                fields=fields,
            )
        ]

        for doc in docs:
            entry_list = (doc.model_dump() if isinstance(doc, BaseModel) else doc)[
                "entries"
            ].values()

            for entry_dict in entry_list:
                if not compatible_only:
                    entry_dict["correction"] = 0.0
                    entry_dict["energy_adjustments"] = []

                if (
                    property_data
                ):  # merge property_data, retaining entry data (e.g. `oxidation_states`)
                    entry_dict["data"] |= {prop: doc[prop] for prop in property_data}

                # Need to store object to permit de-duplication
                entries.add(
                    TypeAdapter(ComputedStructureEntryType).validate_python(entry_dict)
                )

        if conventional_unit_cell:
            return rescale_to_conventional(
                list(entries), enabled=not self.mute_progress_bars
            )
        return list(entries)

    def get_pourbaix_entries(
        self,
        chemsys: str | list[str] | list[ComputedEntry | ComputedStructureEntry],
        solid_compat: (
            Literal[
                "MaterialsProjectCompatibility", "MaterialsProject2020Compatibility"
            ]
            | Compatibility
            | None
        ) = "MaterialsProject2020Compatibility",
        use_gibbs: Literal[300] | None = None,
    ) -> list[PourbaixEntry]:
        """A helper function to get all entries necessary to generate
        a Pourbaix diagram from the rest interface.

        Args:
            chemsys (str or [str] or Computed(Structure)Entry):
                Chemical system string comprising element
                symbols separated by dashes, e.g., "Li-Fe-O" or List of element
                symbols, e.g., ["Li", "Fe", "O"].

                Can also be a list of Computed(Structure)Entry objects to allow
                for adding extra calculation data to the Pourbaix Diagram.
                If this is set, the chemsys will be inferred from the entries.
            solid_compat: Compatibility scheme used to pre-process solid DFT energies prior
                to applying aqueous energy adjustments.
                May be passed as a string (either "MaterialsProjectCompatibility"
                or "MaterialsProject2020Compatibility"), or as a class instance
                (e.g., MaterialsProject2020Compatibility()).
                If None, solid DFT energies are used as-is.
                Default: MaterialsProject2020Compatibility
            use_gibbs: Set to 300 (for 300 Kelvin) to use a machine learning model to
                estimate solid free energy from DFT energy (see GibbsComputedStructureEntry).
                This can slightly improve the accuracy of the Pourbaix diagram in some
                cases. Default: None. Note that temperatures other than 300K are not
                permitted here, because MaterialsProjectAqueousCompatibility corrections,
                used in Pourbaix diagram construction, are calculated based on 300 K data.

        Returns:
            list of PourbaixEntry
        """
        # imports are not top-level due to expense
        from pymatgen.analysis.pourbaix_diagram import PourbaixEntry
        from pymatgen.entries.compatibility import (
            Compatibility,
            MaterialsProject2020Compatibility,
            MaterialsProjectAqueousCompatibility,
            MaterialsProjectCompatibility,
        )
        from pymatgen.entries.computed_entries import ComputedEntry

        thermo_types = ["GGA_GGA+U"]
        user_entries: list[ComputedEntry | ComputedStructureEntry] = []
        if isinstance(chemsys, list) and all(
            isinstance(v, ComputedEntry | ComputedStructureEntry) for v in chemsys
        ):
            user_entries = [ce.copy() for ce in chemsys]  # type: ignore[union-attr]

            chemsys = sorted(
                {
                    ele.name  # type: ignore[misc]
                    for entry in user_entries
                    for ele in entry.elements
                }
            )

            user_run_types = {
                entry.parameters.get("run_type", "unknown").lower()
                for entry in user_entries
            }
            if any("r2scan" in rt for rt in user_run_types):
                thermo_types = ["GGA_GGA+U_R2SCAN"]

        if solid_compat == "MaterialsProjectCompatibility":
            solid_compat = MaterialsProjectCompatibility()
        elif solid_compat == "MaterialsProject2020Compatibility":
            solid_compat = MaterialsProject2020Compatibility()
        elif isinstance(solid_compat, Compatibility) or solid_compat is None:
            pass
        else:
            raise ValueError(
                "Solid compatibility can only be 'MaterialsProjectCompatibility', "
                "'MaterialsProject2020Compatibility', None, or an instance of a Compatibility class"
            )

        pbx_entries = []

        if isinstance(chemsys, str):
            chemsys = chemsys.split("-")
        # capitalize and sort the elements
        sorted_chemsys: list[str] = sorted(e.capitalize() for e in chemsys)  # type: ignore[union-attr]

        # Get ion entries first, because certain ions have reference
        # solids that aren't necessarily in the chemsys (Na2SO4)

        # download the ion reference data from MPContribs
        ion_data = self.get_ion_reference_data_for_chemsys(sorted_chemsys)

        # build the PhaseDiagram for get_ion_entries
        ion_ref_comps = [
            Ion.from_formula(d["data"]["RefSolid"]).composition for d in ion_data
        ]
        ion_ref_elts = set(
            itertools.chain.from_iterable(i.elements for i in ion_ref_comps)
        )
        # TODO - would be great if the commented line below would work
        # However for some reason you cannot process GibbsComputedStructureEntry with
        # MaterialsProjectAqueousCompatibility
        ion_ref_entries: Sequence[
            ComputedEntry | ComputedStructureEntry | GibbsComputedStructureEntry
        ] = (
            self.get_entries_in_chemsys(
                list([str(e) for e in ion_ref_elts] + ["O", "H"]),
                additional_criteria={"thermo_types": thermo_types},
                # use_gibbs=use_gibbs
            )
            + user_entries
        )

        # suppress the warning about supplying the required energies; they will be calculated from the
        # entries we get from MPRester
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore",
                message="You did not provide the required O2 and H2O energies.",
            )
            compat = MaterialsProjectAqueousCompatibility(solid_compat=solid_compat)
        # suppress the warning about missing oxidation states
        n = len(ion_ref_entries)
        with warnings.catch_warnings():
            warnings.filterwarnings(
                "ignore", message="Failed to guess oxidation states.*"
            )
            ion_ref_entries = apply_corrections(
                compat,
                ion_ref_entries,
                description="Applying aqueous corrections",
                log=f"Applying aqueous corrections to {n:,} ion reference entries",
                summary=f"Applied aqueous corrections to {n:,} entries ({{kept:,}} kept)",
                enabled=not self.mute_progress_bars,
            )
        # TODO - if the commented line above would work, this conditional block
        # could be removed
        if use_gibbs:
            ion_ref_entries = self._to_gibbs_entries(ion_ref_entries, use_gibbs)  # type: ignore[arg-type]
        ion_ref_pd = PhaseDiagram(ion_ref_entries)  # type: ignore

        ion_entries = self.get_ion_entries(ion_ref_pd, ion_ref_data=ion_data)
        pbx_entries = [
            PourbaixEntry(e, f"ion-{n}")  # type: ignore[arg-type]
            for n, e in enumerate(ion_entries)
        ]

        # Construct the solid pourbaix entries from filtered ion_ref entries
        extra_elts = (
            set(ion_ref_elts)
            - {Element(s) for s in sorted_chemsys}
            - {Element("H"), Element("O")}
        )
        for entry in ion_ref_entries:
            entry_elts = set(entry.composition.elements)
            # Ensure no OH chemsys or extraneous elements from ion references
            if not (
                entry_elts <= {Element("H"), Element("O")}
                or extra_elts.intersection(entry_elts)
            ):
                # Create new computed entry
                form_e = ion_ref_pd.get_form_energy(entry)  # type: ignore
                new_entry = ComputedEntry(
                    entry.composition, form_e, entry_id=entry.entry_id
                )
                pbx_entry = PourbaixEntry(new_entry)
                pbx_entries.append(pbx_entry)

        return pbx_entries

    @lru_cache
    def get_ion_reference_data(self) -> list[dict]:
        """Download aqueous ion reference data used in the construction of Pourbaix diagrams.

        Use this method to examine the ion reference data and to add additional
        ions if desired. The data returned from this method can be passed to
        get_ion_entries().

        Data are retrieved from the Aqueous Ion Reference Data project
        hosted on MPContribs. Refer to that project and its associated documentation
        for more details about the format and meaning of the data.

        Returns:
            [dict]: Among other data, each record contains 1) the experimental ion  free energy, 2) the
                formula of the reference solid for the ion, and 3) the experimental free energy of the
                reference solid. All energies are given in kJ/mol. An example is given below.

                {'identifier': 'Li[+]',
                'formula': 'Li[+]',
                'data': {'charge': {'display': '1.0', 'value': 1.0, 'unit': ''},
                'ΔGᶠ': {'display': '-293.71 kJ/mol', 'value': -293.71, 'unit': 'kJ/mol'},
                'MajElements': 'Li',
                'RefSolid': 'Li2O',
                'ΔGᶠRefSolid': {'display': '-561.2 kJ/mol', 'value': -561.2, 'unit': 'kJ/mol'},
                'reference': 'H. E. Barner and R. V. Scheuerman, Handbook of thermochemical data for
                compounds and aqueous species, Wiley, New York (1978)'}}
        """
        return self.contribs.query_contributions(  # type: ignore
            query={"project": "ion_ref_data"},
            fields=["identifier", "formula", "data"],
            paginate=True,
        ).get(
            "data"
        )  # type: ignore

    def get_ion_reference_data_for_chemsys(self, chemsys: str | list) -> list[dict]:
        """Download aqueous ion reference data used in the construction of Pourbaix diagrams.

        Use this method to examine the ion reference data and to add additional
        ions if desired. The data returned from this method can be passed to
        get_ion_entries().

        Data are retrieved from the Aqueous Ion Reference Data project
        hosted on MPContribs. Refer to that project and its associated documentation
        for more details about the format and meaning of the data.

        Args:
            chemsys (str or [str]): Chemical system string comprising element
                symbols separated by dashes, e.g., "Li-Fe-O" or List of element
                symbols, e.g., ["Li", "Fe", "O"].

        Returns:
            [dict]: Among other data, each record contains 1) the experimental ion  free energy, 2) the
                formula of the reference solid for the ion, and 3) the experimental free energy of the
                reference solid. All energies are given in kJ/mol. An example is given below.

                {'identifier': 'Li[+]',
                'formula': 'Li[+]',
                'data': {'charge': {'display': '1.0', 'value': 1.0, 'unit': ''},
                'ΔGᶠ': {'display': '-293.71 kJ/mol', 'value': -293.71, 'unit': 'kJ/mol'},
                'MajElements': 'Li',
                'RefSolid': 'Li2O',
                'ΔGᶠRefSolid': {'display': '-561.2 kJ/mol', 'value': -561.2, 'unit': 'kJ/mol'},
                'reference': 'H. E. Barner and R. V. Scheuerman, Handbook of thermochemical data for
                compounds and aqueous species, Wiley, New York (1978)'}}
        """
        ion_data = self.get_ion_reference_data()

        if isinstance(chemsys, str):
            chemsys = chemsys.split("-")
        return [d for d in ion_data if d["data"]["MajElements"] in chemsys]

    def get_ion_entries(
        self, pd: PhaseDiagram, ion_ref_data: list[dict] | None = None
    ) -> list[IonEntry]:
        """Retrieve IonEntry objects that can be used in the construction of
        Pourbaix Diagrams. The energies of the IonEntry are calculaterd from
        the solid energies in the provided Phase Diagram to be
        consistent with experimental free energies.

        NOTE! This is an advanced method that assumes detailed understanding
        of how to construct computational Pourbaix Diagrams. If you just want
        to build a Pourbaix Diagram using default settings, use get_pourbaix_entries.

        Args:
            pd: Solid phase diagram on which to construct IonEntry. Note that this
                Phase Diagram MUST include O and H in its chemical system. For example,
                to retrieve IonEntry for Ti, the phase diagram passed here should contain
                materials in the H-O-Ti chemical system. It is also assumed that solid
                energies have already been corrected with MaterialsProjectAqueousCompatibility,
                which is necessary for proper construction of Pourbaix diagrams.
            ion_ref_data: Aqueous ion reference data. If None (default), the data
                are downloaded from the Aqueous Ion Reference Data project hosted
                on MPContribs. To add a custom ionic species, first download
                data using get_ion_reference_data, then add or customize it with
                your additional data, and pass the customized list here.

        Returns:
            [IonEntry]: IonEntry are similar to PDEntry objects. Their energies
                are free energies in eV.
        """
        # determine the chemsys from the phase diagram
        chemsys = "-".join([el.symbol for el in pd.elements])

        # raise ValueError if O and H not in chemsys
        if "O" not in chemsys or "H" not in chemsys:
            raise ValueError(
                "The phase diagram chemical system must contain O and H! Your"
                f" diagram chemical system is {chemsys}."
            )

        ion_data = ion_ref_data or self.get_ion_reference_data_for_chemsys(chemsys)

        # position the ion energies relative to most stable reference state
        ion_entries = []
        for _, i_d in enumerate(ion_data):
            ion = Ion.from_formula(i_d["formula"])
            refs = [
                e
                for e in pd.all_entries
                if e.composition.reduced_formula == i_d["data"]["RefSolid"]
            ]
            if not refs:
                raise ValueError("Reference solid not contained in entry list")
            stable_ref = sorted(refs, key=lambda x: x.energy_per_atom)[0]
            rf = stable_ref.composition.get_reduced_composition_and_factor()[1]

            # TODO - need a more robust way to convert units
            # use pint here?
            if i_d["data"]["ΔGᶠRefSolid"]["unit"] == "kJ/mol":
                # convert to eV/formula unit
                ref_solid_energy = i_d["data"]["ΔGᶠRefSolid"]["value"] / 96.485
            elif i_d["data"]["ΔGᶠRefSolid"]["unit"] == "MJ/mol":
                # convert to eV/formula unit
                ref_solid_energy = i_d["data"]["ΔGᶠRefSolid"]["value"] / 96485
            else:
                raise ValueError(
                    f"Ion reference solid energy has incorrect unit {i_d['data']['ΔGᶠRefSolid']['unit']}"
                )
            solid_diff = pd.get_form_energy(stable_ref) - ref_solid_energy * rf
            elt = i_d["data"]["MajElements"]
            correction_factor = ion.composition[elt] / stable_ref.composition[elt]
            # TODO - need a more robust way to convert units
            # use pint here?
            if i_d["data"]["ΔGᶠ"]["unit"] == "kJ/mol":
                # convert to eV/formula unit
                ion_free_energy = i_d["data"]["ΔGᶠ"]["value"] / 96.485
            elif i_d["data"]["ΔGᶠ"]["unit"] == "MJ/mol":
                # convert to eV/formula unit
                ion_free_energy = i_d["data"]["ΔGᶠ"]["value"] / 96485
            else:
                raise ValueError(
                    f"Ion free energy has incorrect unit {i_d['data']['ΔGᶠ']['unit']}"
                )
            energy = ion_free_energy + solid_diff * correction_factor
            ion_entries.append(IonEntry(ion, energy))

        return ion_entries

    def get_entry_by_material_id(
        self,
        material_id: str,
        compatible_only: bool = True,
        property_data: list[str] | None = None,
        conventional_unit_cell: bool = False,
        **kwargs,
    ):
        """Get all ComputedEntry objects corresponding to a material_id.

        Args:
            material_id (str): Materials Project material_id (a string,
                e.g., mp-1234).
            compatible_only (bool): Whether to return only "compatible"
                entries. Compatible entries are entries that have been
                processed using the MaterialsProject2020Compatibility class,
                which performs adjustments to allow mixing of GGA and GGA+U
                calculations for more accurate phase diagrams and reaction
                energies. This data is obtained from the core "thermo" API endpoint.
            property_data (list): Specify additional properties to include in
                entry.data. If None, only default data is included. Should be a subset of
                input parameters in the 'MPRester.thermo.available_fields' list.
            conventional_unit_cell (bool): Whether to get the standard
                conventional unit cell
            kwargs : Other kwargs to pass to `get_entries`
        Returns:
            List of ComputedEntry or ComputedStructureEntry object.
        """
        return self.get_entries(
            material_id,
            compatible_only=compatible_only,
            property_data=property_data,
            conventional_unit_cell=conventional_unit_cell,
            **kwargs,
        )

    def _get_unmixed_entries(
        self, chemsyses: list[str], **kwargs
    ) -> list[ComputedStructureEntry]:
        """Get the GGA(+U) and r2SCAN entries for `chemsyses` as separate, un-mixed entries.

        `MaterialsProjectDFTMixingScheme` needs both functionals side by side, as returned
        by this helper function, while entries returned by the mixed thermo type cannot be
        used with it.
        """
        return [
            entry
            for thermo_type in (ThermoType.GGA_GGA_U, ThermoType.R2SCAN)
            for entry in self.get_entries(
                chemsyses,
                compatible_only=True,
                additional_criteria={"thermo_types": [thermo_type.value]},
                **kwargs,
            )
        ]

    _get_conventional_cell_entry = staticmethod(get_conventional_cell_entry)

    def _to_gibbs_entries(
        self, entries: Sequence[ComputedStructureEntry], temp: float
    ) -> list[GibbsComputedStructureEntry]:
        """Replace `entries` with GibbsComputedStructureEntry estimates at `temp` K."""
        from pymatgen.entries.computed_entries import GibbsComputedStructureEntry

        # pymatgen builds a phase diagram and converts each entry internally,
        # with no hook to count progress, so this is a status line:
        with status(
            f"Estimating Gibbs free energies at {temp:g} K for {len(entries):,} entries...",
            enabled=not self.mute_progress_bars,
        ):
            return GibbsComputedStructureEntry.from_entries(list(entries), temp=temp)

    def get_entries_in_chemsys(
        self,
        elements: str | list[str],
        use_gibbs: int | None = None,
        compatible_only: bool = True,
        property_data: list[str] | None = None,
        conventional_unit_cell: bool = False,
        additional_criteria: dict | None = None,
        **kwargs,
    ) -> list[ComputedStructureEntry] | list[GibbsComputedStructureEntry]:
        """Helper method to get a list of ComputedEntries in a chemical system.
        For example, elements = ["Li", "Fe", "O"] will return a list of all
        entries in the parent Li-Fe-O chemical system, as well as all subsystems
        (i.e., all LixOy, FexOy, LixFey, LixFeyOz, Li, Fe and O phases). Extremely
        useful for creating phase diagrams of entire chemical systems.

        Note that by default this returns mixed GGA/GGA+U/r2SCAN entries. For others,
        pass GGA/GGA+U, or R2SCAN as thermo_types in additional_criteria.

        Mixed entries are taken from the MP-built phase diagram for the whole chemical
        system, so they share one energy scale and reproduce the hull shown on
        https://materialsproject.org; ``property_data`` fields are attached to the
        served entries after the fact, and any further ``additional_criteria`` narrow
        the served entries to the materials matching them (with MP's own semantics,
        i.e. ``is_stable`` / ``energy_above_hull`` refer to each material's `own` thermo
        doc; entries with no mixed-type thermo doc, which can occur when the mixing
        scheme is re-applied locally when MP has no pre-built diagram, are then dropped).
        Passing ``compatible_only = False`` cannot be served that way and returns
        entries that are *not* immediately suitable for constructing a phase diagram,
        with a warning. When MP has no pre-built diagram for the system, the mixing
        scheme is re-applied locally (logged as a warning, with a progress bar).

        Args:
            elements (str or [str]): Parent chemical system string comprising element
                symbols separated by dashes, e.g., "Li-Fe-O" or List of element
                symbols, e.g., ["Li", "Fe", "O"].
            use_gibbs: If None (default), DFT energy is returned. If a number, return
                the free energy of formation estimated using a machine learning model
                (see GibbsComputedStructureEntry). The number is the temperature in
                Kelvin at which to estimate the free energy. Must be between 300 K and
                2000 K.
            compatible_only (bool): Whether to return only "compatible"
                entries. Compatible entries are entries that have been
                processed using the MaterialsProject2020Compatibility class,
                which performs adjustments to allow mixing of GGA and GGA+U
                calculations for more accurate phase diagrams and reaction
                energies. This data is obtained from the core "thermo" API endpoint.
            property_data (list): Specify additional properties to include in
                entry.data. If None, only default data is included. Should be a subset of
                input parameters in the 'MPRester.thermo.available_fields' list.
            conventional_unit_cell (bool): Whether to get the standard
                conventional unit cell
            additional_criteria (dict): Any additional criteria to pass. The keys and values should
                correspond to proper function inputs to `MPRester.thermo.search`. For instance,
                if you are only interested in entries on the convex hull, you could pass
                {"energy_above_hull": (0.0, 0.0)} or {"is_stable": True}, or if you are only interested
                in entry data
            kwargs : Other kwargs to pass to `get_entries`
        Returns:
            List of ComputedStructureEntry.
        """
        if isinstance(elements, str):
            elements = elements.split("-")

        # 9 elements would be sum_{i=1}^{9} (9 choose i) = 511
        # From testing, this is the highest number of chemsys
        # we can query before URI lengths are exceeded
        if len(elements_set := set(elements)) > 9:  # remove duplicate elements
            raise MPRestError(
                "Please specify fewer elements to query by, "
                "or identify a subset of relevant chemical systems to query first."
            )

        all_chemsyses = _all_subchemsyses(elements_set)

        additional_criteria = {
            **DEFAULT_THERMOTYPE_CRITERIA,
            **(additional_criteria or {}),
        }  # default thermo type unless the caller explicitly overrides

        # The mixing correction stored on a mixed GGA(+U)/r2SCAN entry is referenced to the hull
        # of the one chemical system that entry's thermo doc was built for, so the served entries
        # cannot be pooled _across subsystems_ -- they end up on different absolute energy scales
        # (issue #1104). Thus we serve MP's phase diagram; built with mixing applied across the
        # full system, thus self-consistent by construction and identical to the MP website:
        mixed = set(additional_criteria["thermo_types"]) == {"GGA_GGA+U_R2SCAN"}
        consistent = mixed and compatible_only
        extra_criteria = {
            k: v for k, v in additional_criteria.items() if k != "thermo_types"
        }

        entries: list[ComputedStructureEntry] | None = None
        if consistent:
            phase_diagram = self.materials.thermo.get_phase_diagram_from_chemsys(
                "-".join(sorted(elements_set)),
                thermo_type=additional_criteria["thermo_types"][0],
            )  # default, mixed thermotype; takes a single type, not a list
            if phase_diagram is not None:
                entries = list(phase_diagram.all_entries)

                if property_data:  # decorate the served entries post-hoc
                    docs = self.materials.thermo.search(
                        chemsys=all_chemsyses,
                        thermo_types=additional_criteria["thermo_types"],
                        all_fields=False,
                        fields=["material_id", *property_data],
                    )
                    props = {
                        str(doc["material_id"]): {p: doc[p] for p in property_data}
                        for doc in docs
                    }
                    no_doc = dict.fromkeys(property_data)
                    missing = []
                    for entry in entries:  # served entries carry `material_id`
                        material_id = str(entry.data["material_id"])
                        if material_id not in props:
                            missing.append(material_id)
                        entry.data |= props.get(material_id, no_doc)
                    if missing:  # e.g. materials removed since an older `db_version`
                        logger.warning(
                            f"No thermo document was found for {', '.join(missing)} in "
                            f"database version {self.current_db_version} (used for REST "
                            "queries), so their `property_data` fields are None."
                        )

            if entries is None:
                # MP has no pre-built diagram for this system, so redo the mixing here as MP does when
                # building PDs. Mixing scheme is chemical-system dependent, so this can anchor on a
                # different hull than MP did/would, and it drops entries it cannot place.
                # A data event the caller can't change, so a log record (not a warning):
                MaterialsProjectDFTMixingScheme = mixing_scheme_class()

                chemsys = "-".join(sorted(elements_set))
                logger.warning(
                    f"The Materials Project has no pre-built phase diagram for {chemsys}, "
                    "so a common energy scale is being reconstructed locally with the "
                    "GGA(+U)/r2SCAN mixing scheme. Energies and hull distances may differ "
                    "slightly from https://materialsproject.org, and entries the mixing "
                    "scheme cannot place are dropped."
                )
                unmixed = self._get_unmixed_entries(
                    all_chemsyses, property_data=property_data, **kwargs
                )
                n = len(unmixed)
                entries = apply_corrections(
                    # strict structure matching, as for MP's pre-built phase diagrams
                    MaterialsProjectDFTMixingScheme(fuzzy_matching=False),
                    unmixed,
                    description="Re-mixing GGA(+U)/r2SCAN entries",
                    log=f"Re-mixing {n:,} GGA(+U)/r2SCAN entries onto a common energy scale",
                    summary=f"Re-mixed {n:,} entries onto a common energy scale "
                    "({kept:,} kept)",
                    enabled=not self.mute_progress_bars,
                )

            if extra_criteria:
                # narrow the common-scale entries post-hoc, with MP's own criteria semantics
                # (querying with the criteria directly returns per-material corrected entries
                # which do not share a common energy scale):
                matching_ids = {
                    str(doc["material_id"])
                    for doc in self.materials.thermo.search(
                        chemsys=all_chemsyses,
                        thermo_types=additional_criteria["thermo_types"],
                        all_fields=False,
                        fields=["material_id"],
                        **extra_criteria,
                    )
                }
                entries = [
                    entry
                    for entry in entries
                    if str(entry.data["material_id"]) in matching_ids
                ]
        else:  # non-consistent
            if mixed:
                mp_warning(
                    "Mixed GGA(+U)/r2SCAN entries can only be placed on a common energy scale "
                    "with `compatible_only = True`, so these uncorrected entries are not "
                    "suitable for constructing a phase diagram. Either use "
                    "`compatible_only = True`, or request a single functional with "
                    '`additional_criteria = {"thermo_types": ["GGA_GGA+U"]}`.',
                    stacklevel=2,
                )

            entries = self.get_entries(
                all_chemsyses,
                compatible_only=compatible_only,
                property_data=property_data,
                additional_criteria=additional_criteria,
                **kwargs,
            )

        if conventional_unit_cell:
            # reshaped here rather than in the queries above, so that structure matching in the mixing
            # scheme sees the original cells, and so that every energy adjustment is scaled appropriately:
            entries = rescale_to_conventional(
                entries, enabled=not self.mute_progress_bars
            )

        if use_gibbs:
            return self._to_gibbs_entries(entries, use_gibbs)

        return entries

    def get_bandstructure_by_material_id(
        self,
        material_id: str,
        path_type: BSPathType = BSPathType.setyawan_curtarolo,
        line_mode=True,
        load_projections: bool = False,
    ):
        """Get the band structure pymatgen object associated with a Materials Project ID.

        Arguments:
            material_id (str): Materials Project ID for a material
            path_type (BSPathType): k-point path selection convention
            line_mode (bool): Whether to return data for a line-mode calculation
            load_projections (bool) : Optionally load atom- and spin-projected
                bandstructure, if available.

        Returns:
            bandstructure (BandStructure | BandStructureSymmLine): BandStructure or BandStructureSymmLine object
        """
        return self.materials.electronic_structure_bandstructure.get_bandstructure_from_material_id(  # type: ignore
            material_id=material_id,
            path_type=path_type,
            line_mode=line_mode,
            load_projections=load_projections,
        )

    def get_dos_by_material_id(
        self, material_id: str, load_projections: bool = False
    ) -> Dos:
        """Get the density of states pymatgen object associated with a Materials Project ID.

        Arguments:
            material_id (str): Materials Project ID for a material
            load_projections (bool) : Optionally load atom- and spin-orbital-projected
                DOS, if available.

        Returns:
            pymatgen Dos
        """
        return self.materials.electronic_structure_dos.get_dos_from_material_id(
            material_id,
            load_projections=load_projections,
        )

    def get_phonon_dos_by_material_id(
        self,
        material_id: str,
        phonon_method: Literal["pheasy", "dfpt"] | None = None,
        version: str | None = None,
    ) -> PhononDOS | dict[str, Any]:
        """Get phonon density of states data corresponding to a material_id.

        Args:
            material_id (str): Materials Project material_id.
            phonon_method (str or None): phonon method, i.e. pheasy or dfpt. By default,
                the method is chosen from the material's data: pheasy if it has it,
                otherwise dfpt. If the pheasy calculation has no DOS, the dfpt one
                is used (with a warning). A method passed explicitly is never replaced.
            version (str or None): release version of Materials Project's Harmonic Phonon
                Database, e.g. "v1.2". By default the latest release.

        Returns:
            dos (PhononDOS): PhononDOS object
        """
        return self.materials.phonon.get_dos_from_material_id(
            material_id=material_id, phonon_method=phonon_method, version=version
        )

    def get_phonon_bandstructure_by_material_id(
        self,
        material_id: str,
        phonon_method: Literal["pheasy", "dfpt"] | None = None,
        path_type: str | BSPathType = BSPathType.setyawan_curtarolo,
        version: str | None = None,
    ) -> PhononBS | dict[str, Any]:
        """Get phonon dispersion data corresponding to a material_id.

        Args:
            material_id (str): Materials Project material_id.
            phonon_method (str or None): phonon method, i.e. pheasy or dfpt. By default,
                the method is chosen from the material's data: pheasy if it has it,
                otherwise dfpt. If the pheasy calculation has no band structure,
                the dfpt one is used (with a warning). A method passed explicitly
                is never replaced.
            path_type (BSPathType or str): k-path selection convention for the band structure.
                pheasy has all conventions; dfpt only has setyawan_curtarolo.
            version (str or None): release version of Materials Project's Harmonic Phonon
                Database, e.g. "v1.2". By default the latest release.

        Returns:
            bandstructure (PhononBS): PhononBS object
        """
        return self.materials.phonon.get_bandstructure_from_material_id(
            material_id=material_id,
            phonon_method=phonon_method,
            path_type=path_type,
            version=version,
        )

    def get_wulff_shape(self, material_id: str):
        """Constructs a Wulff shape for a material.

        Args:
            material_id (str): Materials Project material_id, e.g. 'mp-123'.


        Returns:
            pymatgen.analysis.wulff.WulffShape
        """
        from pymatgen.analysis.wulff import WulffShape
        from pymatgen.symmetry.analyzer import SpacegroupAnalyzer

        if isinstance(
            _structure := self.get_structure_by_material_id(material_id, final=True),
            list,
        ):
            structure: Structure = _structure[0]
        else:
            structure = _structure

        doc = self.materials.surface_properties.search(material_ids=material_id)

        if not doc:
            return None

        surfaces: list = doc[0]["surfaces"]

        lattice = (
            SpacegroupAnalyzer(structure).get_conventional_standard_structure().lattice
        )
        miller_energy_map = {}
        for surf in surfaces:
            miller = tuple(surf.miller_index) if surf.miller_index else ()
            # Prefer reconstructed surfaces, which have lower surface energies.
            if (miller not in miller_energy_map) or surf.is_reconstructed:
                miller_energy_map[miller] = surf.surface_energy
        millers, energies = zip(*miller_energy_map.items(), strict=False)
        return WulffShape(lattice, millers, energies)

    def get_charge_density_from_task_id(
        self, task_id: str, inc_task_doc: bool = False
    ) -> Chgcar | tuple[Chgcar, CoreTaskDoc | dict] | None:
        """Get charge density data for a given task_id.

        Arguments:
            task_id (str): A task id
            inc_task_doc (bool): Whether to include the task document in the returned data.

        Returns:
            (Chgcar, (Chgcar, CoreTaskDoc | dict), None): Pymatgen Chgcar object, or tuple with object and CoreTaskDoc
        """
        # TODO: change when `validate_ids` is updated to return AlphaID
        validated_id = AlphaID(validate_ids([task_id])[0].split("-")[-1], prefix="mp")
        chgcar = self.materials.tasks._query_open_data(
            bucket="materialsproject-parsed",
            key=f"chgcars/{validated_id.string}.json.gz",
            decoder=lambda x: load_json(x, deser=True),
        )[0][0]["data"]

        if inc_task_doc:
            task_doc = self.materials.tasks.search(task_ids=task_id)[0]
            return chgcar, task_doc

        return chgcar

    def get_charge_density_from_material_id(
        self, material_id: str, inc_task_doc: bool = False
    ) -> Chgcar | tuple[Chgcar, CoreTaskDoc | dict] | None:
        """Get charge density data for a given Materials Project ID.

        Arguments:
            material_id (str): Material Project ID
            inc_task_doc (bool): Whether to include the task document in the returned data.

        Returns:
            (Chgcar, (Chgcar, CoreTaskDoc | dict), None): Pymatgen Chgcar object,
            or tuple with object and CoreTaskDoc
        """
        # TODO: really we want a recommended task_id for charge densities here
        # this could potentially introduce an ambiguity
        task_ids = self.get_task_ids_associated_with_material_id(
            material_id, calc_types=[CalcType.GGA_Static, CalcType.GGA_U_Static]
        )
        if not task_ids:
            return None

        results: list[_DictLikeAccess] = self.materials.tasks.search(
            task_ids=task_ids, fields=["last_updated", "task_id"]
        )  # type: ignore

        if len(results) == 0:
            return None

        latest_doc = max(results, key=lambda x: x["last_updated"])
        task_id = latest_doc["task_id"]
        return self.get_charge_density_from_task_id(task_id, inc_task_doc)

    def get_download_info(
        self,
        material_ids: str | MPID | list[str | MPID],
        calc_types: list[str | CalcType] | None = None,
        file_patterns: list[str] | None = None,
    ):
        """Get a list of URLs to retrieve raw VASP output files from the NoMaD repository
        Args:
            material_ids (str or MPID, or list thereof): list of material identifiers (mp-id's)
            calc_types (list of str or CalcType): list of calc types to include in download (see CalcType Enum class)
            file_patterns (list): list of wildcard file names to include for each task
        Returns:
            a tuple of 1) a dictionary mapping material_ids to task_ids and
            calc_types, and 2) a list of URLs to download zip archives from
            NoMaD repository. Each zip archive will contain a manifest.json with
            metadata info, e.g. the task/external_ids that belong to a directory.
        """
        mp_warning(
            "Full downloads of raw data are being transitioned to "
            "Materials Project's AWS S3 OpenData buckets. "
            "These features for accessing legacy raw data via NOMAD "
            "are maintained but may not be supported in the future.",
            stacklevel=2,
        )

        # task_id's correspond to NoMaD external_id's
        if isinstance(material_ids, str | MPID):
            material_ids = [material_ids]

        calc_types = (
            [
                t.value if isinstance(t, CalcType) else CalcType(t).value
                for t in calc_types
            ]
            if calc_types
            else []
        )

        meta = defaultdict(list)
        for doc in self.materials.search(  # type: ignore
            task_ids=material_ids,
            fields=["calc_types", "deprecated_tasks", "material_id"],
        ):
            for task_id, calc_type in doc["calc_types"].items():
                if calc_types and calc_type not in calc_types:
                    continue
                mp_id = doc["material_id"]
                meta[mp_id].append(
                    {
                        "task_id": str(AlphaID(task_id, prefix="mp").formatted),
                        "task_id_as_alpha": task_id,
                        "calc_type": calc_type,
                    }
                )

        if not meta:
            raise ValueError(f"No tasks found for material id {material_ids}.")

        # return a list of URLs for NoMaD Downloads containing the list of files
        # for every external_id in `task_ids`
        # For reference, please visit https://nomad-lab.eu/prod/v1/api/v1/extensions/docs#/entries/raw

        # check if these task ids exist on NOMAD
        nomad_check_endpoint = "https://nomad-lab.eu/prod/v1/api/v1/entries/rawdir"
        nomad_download_endpoint = "https://nomad-lab.eu/prod/v1/api/v1/entries/raw"

        task_ids = [t["task_id"] for tl in meta.values() for t in tl]
        task_id_query_params: list[tuple[str, dict]] = [
            (tid, {"json_query": json.dumps({"external_id": tid})}) for tid in task_ids
        ]

        nomad_exist_task_ids = self._check_get_download_info_url_by_task_id(
            prefix=nomad_check_endpoint, task_ids=task_id_query_params
        )

        if len(nomad_exist_task_ids) != len(task_ids):
            self._print_help_message(
                [pair[0] for pair in nomad_exist_task_ids],
                task_ids,
                file_patterns,
                calc_types,
            )

        # generate download links for those that exist
        if file_patterns is not None:
            if len(file_patterns) == 1:
                for _, json_query in nomad_exist_task_ids:
                    json_query["glob_pattern"] = file_patterns[0]
            else:
                re_pattern = "|".join(re.escape(pattern) for pattern in file_patterns)
                for _, json_query in nomad_exist_task_ids:
                    json_query["re_pattern"] = re_pattern

        urls = [
            f"{nomad_download_endpoint}?{urlencode(json_query)}"
            for _, json_query in nomad_exist_task_ids
        ]

        return meta, urls

    def _check_get_download_info_url_by_task_id(
        self, prefix, task_ids
    ) -> list[tuple[str, dict]]:
        return [
            pair
            for pair in task_ids
            if self._check_nomad_exist(url=f"{prefix}?{urlencode(pair[1])}")
        ]

    @staticmethod
    def _check_nomad_exist(url) -> bool:
        response = get(url=url)
        if response.status_code != 200:
            return False
        return response.json()["pagination"]["total"] != 0

    @staticmethod
    def _print_help_message(nomad_exist_task_ids, task_ids, file_patterns, calc_types):
        non_exist_ids = set(task_ids) - set(nomad_exist_task_ids)
        logger.warning(
            f"For file patterns [{file_patterns}] and calc_types [{calc_types}], \n"
            f"the following ids are not found on NOMAD [{list(non_exist_ids)}]. \n"
            f"If you need to upload them, please contact Patrick Huck at phuck@lbl.gov"
        )

    def query(*args, **kwargs):
        """The MPRester().query method has been replaced with the MPRester().summary.search method.
        Note this method also no longer supports direct MongoDB-type queries. For more information,
        please see the new documentation.
        """
        raise NotImplementedError("""
            The MPRester().query method has been replaced with the MPRester().summary.search method.
            Note this method also no longer supports direct MongoDB-type queries. For more information,
            please see the new documentation.
            """)

    def get_cohesive_energy(
        self,
        material_ids: list[MPID | str],
        normalization: Literal["atom", "formula_unit"] = "atom",
    ) -> dict[str, float | None]:
        """Obtain the cohesive energy of the structure(s) corresponding to multiple MPIDs.

        Args:
            material_ids ([MPID | str]) : List of MPIDs to compute cohesive energies.
            normalization (str = "atom" (default) or "formula_unit") :
                Whether to normalize the cohesive energy by the number of atoms (default)
                or by the number of formula units.
                Note that the current default is inconsistent with the legacy API.

        Returns:
            (dict[str,float]) : The cohesive energies (in eV/atom or eV/formula unit) for
            each material, indexed by MPID.
        """
        # Prevent user error
        if isinstance(material_ids, str | MPID):
            raise MPRestError(
                f"Input material IDs (even a single ID) as a list: `[{material_ids}]`"
            )

        entry_preference = {
            k: i for i, k in enumerate(["GGA", "GGA_U", "SCAN", "R2SCAN"])
        }
        run_type_to_dfa = {"GGA": "PBE", "GGA_U": "PBE", "R2SCAN": "r2SCAN"}

        energies: dict[MPID | str, dict[str, dict[str, Any]]] = {
            mp_id: {} for mp_id in material_ids
        }
        entries = self.get_entries(
            material_ids,
            compatible_only=False,
            property_data=None,
            conventional_unit_cell=False,
        )
        for cse in entries:
            entry: dict[str, Any] = {
                "data": cse.data,
                "uncorrected_energy_per_atom": cse.uncorrected_energy_per_atom,
                "composition": cse.composition,
            }

            mp_id = entry["data"]["material_id"]
            if (run_type := entry["data"]["run_type"]) not in energies[mp_id]:
                energies[mp_id][run_type] = {
                    "total_energy_per_atom": float("inf"),
                    "composition": None,
                }

            # Obtain lowest total energy/atom within a given run type
            if (
                entry["uncorrected_energy_per_atom"]
                < energies[mp_id][run_type]["total_energy_per_atom"]
            ):
                energies[mp_id][run_type] = {
                    "total_energy_per_atom": entry["uncorrected_energy_per_atom"],
                    "composition": entry["composition"],
                }

        atomic_energies = self.get_atom_reference_data()

        e_coh_per_atom: dict[str, float | None] = {}
        for mp_id, energy_entries in energies.items():
            if not energy_entries:
                e_coh_per_atom[str(mp_id)] = None
                continue
            # take entry from most reliable and available functional
            prefered_func = sorted(
                list(energy_entries), key=lambda k: entry_preference[k]
            )[-1]
            e_coh_per_atom[str(mp_id)] = self._get_cohesive_energy(
                energy_entries[prefered_func]["composition"],
                energy_entries[prefered_func]["total_energy_per_atom"],
                atomic_energies[run_type_to_dfa.get(prefered_func, prefered_func)],
                normalization=normalization,
            )
        return e_coh_per_atom

    @lru_cache
    def get_atom_reference_data(
        self,
        funcs: tuple[str, ...] = (
            "PBE",
            "SCAN",
            "r2SCAN",
        ),
    ) -> dict[str, dict[str, float]]:
        """Retrieve energies of isolated neutral atoms from MPContribs.

        Args:
            funcs ([str] or None) : list of functionals to retrieve data for.
            Defaults to all available functionals ("PBE", "SCAN", "r2SCAN")
            when set to None.

        Returns:
            (dict[str, dict[str, float]]) : dict containing isolated atom energies,
            indexed first by the functionals in funcs, and second by the atom.
        """
        _atomic_energies = self.contribs.query_contributions(
            query={"project": "isolated_atom_energies"},
            fields=["formula", *[f"data.{dfa}.energy" for dfa in funcs]],
        ).get("data")

        return {
            dfa: {
                entry["formula"]: (
                    entry["data"][f"{dfa}.energy"].value
                    if self.use_document_model
                    else entry["data"][dfa]["energy"]["value"]
                )
                for entry in _atomic_energies
            }
            for dfa in funcs
        }

    @staticmethod
    def _get_cohesive_energy(
        composition: Composition | dict,
        energy_per_atom: float,
        atomic_energies: dict[str, float],
        normalization: Literal["atom", "formula_unit"] = "atom",
    ) -> float:
        """Obtain the cohesive energy of a given composition and energy.

        Args:
            composition (Composition or dict) : the composition of the structure.
            energy_per_atom (float) : the energy per atom of the structure.
            atomic_energies (dict[str,float]) : a dict containing reference total energies
                of neutral atoms.
            normalization (str = "atom" (default) or "formula_unit") :
                Whether to normalize the cohesive energy by the number of atoms (default)
                or by the number of formula units.

        Returns:
            (float) : the cohesive energy per atom.
        """
        comp = Composition(composition).remove_charges()
        atomic_energy = sum(
            coeff * atomic_energies[str(element)] for element, coeff in comp.items()
        )

        natom = sum(comp.values())
        if normalization == "atom":
            return energy_per_atom - atomic_energy / natom
        elif normalization == "formula_unit":
            num_form_unit = comp.get_reduced_composition_and_factor()[1]
            return (energy_per_atom * natom - atomic_energy) / num_form_unit

    def get_stability(
        self,
        entries: list[ComputedEntry | ComputedStructureEntry | PDEntry],
        thermo_type: ThermoType | str = DEFAULT_THERMOTYPE,
    ) -> list[dict[str, Any]] | None:
        """Get the energy above hull of a list of entries.

        Args:
            entries (list of ComputedEntry or ComputedStructureEntry or PDEntry):
                List of entries with energy and composition information to compute
                hull energies. Entries the corrections drop (for the GGA(+U)/r2SCAN
                mixing scheme, those without a structure or `entry_id`, and duplicates
                of a structure) are only assigned an energy above hull if computed
                with the functional the hull is anchored on, else None.
            thermo_type (str or ThermoType) : The hull type to use.
                Defaults to ThermoType.GGA_GGA_U_R2SCAN.

        Returns:
        list of dict:
            {
                "e_above_hull": float | None, # energy above the hull, or None
                "composition": dict[str,float], # composition as dict
                "energy": float, # energy with mixing / corrections
                "entry_id": str, # optional identifier
            }
        """
        chemsys: set[SpeciesLike] = {
            ele for entry in entries for ele in entry.composition.elements
        }
        chemsys_str = "-".join(sorted(str(ele) for ele in chemsys))

        thermo_type_valid_str: str = (
            ThermoType(thermo_type).value
            if (isinstance(thermo_type, str) and thermo_type != "r2SCAN")
            else str(thermo_type)
        )

        corrector: Compatibility | None = None
        if thermo_type_valid_str == ThermoType.GGA_GGA_U.value:
            from pymatgen.entries.compatibility import MaterialsProject2020Compatibility

            corrector = MaterialsProject2020Compatibility()

        elif thermo_type_valid_str == ThermoType.GGA_GGA_U_R2SCAN.value:
            MaterialsProjectDFTMixingScheme = mixing_scheme_class()

            corrector = MaterialsProjectDFTMixingScheme(run_type_2="r2SCAN")

        try:
            pd = self.materials.thermo.get_phase_diagram_from_chemsys(
                chemsys_str, thermo_type=thermo_type_valid_str
            )
        except MPRestError:
            pd = None

        if not pd:
            logger.warning(
                f"No phase diagram data available for chemical system {chemsys_str} "
                f"and thermo type {thermo_type_valid_str}."
            )
            return None

        joint_entries: Sequence[ComputedEntry | ComputedStructureEntry | PDEntry] = [
            *entries,
            *(
                self._get_unmixed_entries(_all_subchemsyses(str(el) for el in chemsys))
                if thermo_type_valid_str == ThermoType.GGA_GGA_U_R2SCAN.value
                else pd.all_entries
            ),  # `pd.all_entries` for a mixed hull hold one already-mixed entry per material,
        ]  # which the mixing scheme cannot re-process (needs the GGA(+U) and r2SCAN entries
        # side by side), and silently drops every entry it cannot pair up -- so we fetch
        # separately in the mixed case

        if corrector is None:
            processed = list(joint_entries)
        else:
            n_mp = len(joint_entries) - len(entries)
            mixing = thermo_type_valid_str == ThermoType.GGA_GGA_U_R2SCAN.value
            action = "Re-mixing" if mixing else "Correcting"
            processed = apply_corrections(
                corrector,
                joint_entries,
                description=f"{action} your entries with MP's",
                log=(
                    f"{action} {len(entries):,} of your entries with {n_mp:,} MP entries "
                    + (
                        "onto a common GGA(+U)/r2SCAN energy scale"
                        if mixing
                        else f"using {type(corrector).__name__}"
                    )
                ),
                summary=(
                    f"{'Re-mixed' if mixing else 'Corrected'} {len(joint_entries):,} "
                    "entries ({kept:,} kept)"
                ),
                enabled=not self.mute_progress_bars,
            )
        new_pd = PhaseDiagram(processed)  # type: ignore[arg-type]

        # The corrector works in place, so the entries it kept are the input objects. The
        # mixing scheme leaves the energies of the functional the hull is anchored on as
        # compat_1/compat_2 corrected them, so entries of that functional it dropped (e.g.
        # duplicates of MP structures) are on the hull's scale once corrected the same way
        kept = {id(entry) for entry in processed}
        anchor_run_types: list[str] = []
        anchor_compat: Compatibility | None = None
        if isinstance(corrector, mixing_scheme_class()):
            # it only keeps r2SCAN entries unadjusted if the hull is anchored on r2SCAN
            r2scan_anchored = any(
                e.parameters["run_type"] in corrector.valid_rtypes_2
                and not e.energy_adjustments
                for e in processed
                if isinstance(e, ComputedStructureEntry)  # all the scheme keeps
            )
            anchor_run_types, anchor_compat = (
                (corrector.valid_rtypes_2, corrector.compat_2)
                if r2scan_anchored
                else (corrector.valid_rtypes_1, corrector.compat_1)
            )

        def placed(entry):
            """`entry` with its energy on the hull's scale, or None if it isn't."""
            if id(entry) in kept:
                return entry
            if entry.parameters.get("run_type") not in anchor_run_types:
                return None
            if anchor_compat is None:  # not corrected (r2SCAN's compat_2 here)
                return entry
            try:  # MP2020's POTCAR check raises for entries without POTCAR info
                return anchor_compat.process_entry(entry, inplace=False)
            except (KeyError, ValueError):
                return None

        results, unplaced = [], []
        for idx, entry in enumerate(entries):
            label = getattr(entry, "entry_id", None) or f"user-entry-{idx}"
            if (placement := placed(entry)) is None:
                unplaced.append(label)
            results.append(
                {
                    "e_above_hull": (
                        None
                        if placement is None
                        # a dropped entry is not on the hull, so can lie below it
                        else new_pd.get_e_above_hull(placement, allow_negative=True)
                    ),
                    "composition": entry.composition.as_dict(),
                    "energy": (entry if placement is None else placement).energy,
                    "entry_id": label,
                }
            )
        if unplaced:
            mp_warning(
                f"{type(corrector).__name__} dropped {len(unplaced):,} of your entries, "
                f"which are off the {thermo_type_valid_str} hull's energy scale, so their "
                f"`e_above_hull` is None: {', '.join(unplaced)}",
                stacklevel=2,
            )
        return results

    def get_oxygen_evolution(
        self,
        material_id: str | MPID | AlphaID,
        working_ion: str | Element,
        thermo_type: str | ThermoType = DEFAULT_THERMOTYPE,
    ) -> dict[str, np.ndarray]:
        """Get the amount of O2 evolved at a range of temperatures.

        Args:
        material_id (str, MPID, or AlphaID) : identifier of the material to compute
        working_ion (str or Element) : The working ion of the battery material
        thermo_type (str or ThermoType) : The hull type to use.
            Defaults to ThermoType.GGA_GGA_U_R2SCAN.

        Returns:
        dict of str to np.ndarray :
        {
            "mu": np.ndarray[float], # the chemical potential in eV/atom
            "reaction": np.ndarray[str], # the redox reaction
            "evolution": np.ndarray[float], # the number of O2 evolved in the redox, per formula unit
            "temperature": np.ndarray[float], # the temperature in K
        }

        Raises:
        ValueError : If no insertion electrode data for the combination of material_id
            and working_ion could be found, or if the entry contains no oxygen.
        """
        working_ion = (
            Element[working_ion] if isinstance(working_ion, str) else working_ion
        )
        formatted_mpid = AlphaID(material_id).string
        electrode_docs = self.materials.insertion_electrodes.search(
            battery_ids=[f"{formatted_mpid}_{working_ion.value}"],
            fields=["chemsys", "electrode_object", "framework"],
        )
        if len(electrode_docs) == 0:
            raise ValueError(
                "No available insertion electrode data with MPID = "
                f"{formatted_mpid} and working ion {working_ion.value}"
            )
        if Element.O not in {
            Element(ele) for ele in electrode_docs[0].chemsys.split("-")
        }:
            raise ValueError(
                f"No oxygen in the host framework {electrode_docs[0].framework}"
            )

        inserted_chemsys = "-".join(
            sorted({working_ion.value, *electrode_docs[0].chemsys.split("-")})
        )
        unique_composition = {
            entry.composition
            for entry in electrode_docs[0].electrode_object.get_all_entries()
        }

        phase_diagram = self.materials.thermo.get_phase_diagram_from_chemsys(
            inserted_chemsys,
            thermo_type=ThermoType(thermo_type),
        )
        return OxygenEvolution().get_oxygen_evolution_from_phase_diagram(
            phase_diagram,
            unique_composition,
        )

    def _db_version_check(self) -> None:
        """Print the database version and note if it has changed since last use."""
        import yaml  # type: ignore[import-untyped]

        old_db_version = None
        if MAPI_CLIENT_SETTINGS.LOG_FILE.exists():
            old_db_version = (
                yaml.safe_load(MAPI_CLIENT_SETTINGS.LOG_FILE.read_text()) or {}
            ).get("MAPI_DB_VERSION", None)

            # Handle legacy pymatgen behavior
            if not isinstance(old_db_version, str):
                old_db_version = None

        if old_db_version and old_db_version != self.db_version:
            print_notice(
                "Materials Project database version changed: "
                f"v{old_db_version} → v{self.db_version}",
                style="mp.warning",
            )
        else:
            print_notice(f"Materials Project database version: v{self.db_version}")

        if old_db_version != self.db_version:
            MAPI_CLIENT_SETTINGS.LOG_FILE.write_text(
                yaml.safe_dump({"MAPI_DB_VERSION": self.db_version})
            )

            if old_db_version:
                mp_warning(
                    "Materials Project database version has changed "
                    f"from v{old_db_version} to v{self.db_version}.",
                    stacklevel=2,
                )
