"""Tests for the References (literature DOI) client helpers.

These pin the client against the mpcontribs-api ``references`` collection
contract:

* reading references is open to anyone; create/update/delete require admin or
  persson-group auth. Authorization is enforced server-side -- the client does
  no auth of its own; it builds requests, forwards them, and surfaces whatever
  error payload the server returns.
* ``contributed_by`` is set server-side from the authenticated user and ``id``
  is server-assigned, so the client never sends either.
* resubmitting an existing DOI merges ``mp_ids``/``chemical_systems``
  server-side; the client just returns the server's response.

The client is built offline exactly like ``test_client.test_mock`` (patched
spec loader + ``_version`` short-circuits under pytest), then a fake
``references`` resource is injected because the minimal spec defines none.
"""

from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel

from mp_api.client.contribs import client as cc
from mp_api.client.contribs.client import ContribsClient
from mp_api.client.contribs.schemas import ContribsReference
from mp_api.client.core.exceptions import MPContribsClientError

MINIMAL_SPEC = {
    "swagger": "2.0",
    "paths": {},
    "info": {"title": "Swagger", "version": "0.0"},
}


def _ref(
    doi="10.1038/nphys1170",
    mp_ids=None,
    chemical_systems=None,
    contributed_by="persson-group:someone",
    _id="ref-1",
):
    """A reference document shaped as the server serializes it."""
    return {
        "id": _id,
        "doi": doi,
        "contributed_by": contributed_by,
        "mp_ids": mp_ids or [],
        "chemical_systems": chemical_systems or [],
    }


@pytest.fixture
def client():
    with patch(
        "bravado.swagger_model.Loader.load_spec",
        new=MagicMock(return_value=MINIMAL_SPEC),
    ):
        with ContribsClient(host="localhost:10000", headers={"a": "b"}) as c:
            # The minimal spec has no `references` resource and no
            # `ReferencesSchema`, so inject a fake resource and skip the
            # swagger payload validation (both exist on a live server).
            c.references = MagicMock()
            c._is_valid_payload = MagicMock()
            yield c


# --------------------------------------------------------------------------
# ContribsReference schema
# --------------------------------------------------------------------------


def test_to_draft_strips_server_assigned_fields():
    ref = ContribsReference(
        doi="10.1038/nphys1170",
        mp_ids=["mp-149"],
        chemical_systems=["O-Si"],
        contributed_by="persson-group:someone",  # server-authoritative
        id="server-assigned",
    )
    # contributed_by (from auth) and id (server-assigned) are never submitted
    assert ref.to_draft() == {
        "doi": "10.1038/nphys1170",
        "mp_ids": ["mp-149"],
        "chemical_systems": ["O-Si"],
    }


def test_reference_defaults_and_dict_access():
    ref = ContribsReference(doi="10.1/x")
    assert ref.mp_ids == [] and ref.chemical_systems == []
    assert ref.contributed_by is None and ref.id is None
    # _DictLikeAccess behaviour
    assert ref["doi"] == "10.1/x"
    assert ref.get("missing", "fallback") == "fallback"


def test_reference_mutable_default_lists_not_shared():
    a = ContribsReference(doi="10.1/a")
    b = ContribsReference(doi="10.1/b")
    a.mp_ids.append("mp-1")
    assert b.mp_ids == []  # each instance owns its own list


# --------------------------------------------------------------------------
# submit_reference
# --------------------------------------------------------------------------


def test_submit_reference_allows_bare_doi(client):
    client.references.createReference.return_value.result.return_value = _ref()

    client.submit_reference("10.1038/nphys1170")

    client.references.createReference.assert_called_once()
    payload = client.references.createReference.call_args.kwargs["reference"]
    assert payload == {
        "doi": "10.1038/nphys1170",
        "mp_ids": [],
        "chemical_systems": [],
    }


def test_submit_reference_sends_only_client_supplied_fields(client):
    client.references.createReference.return_value.result.return_value = _ref(
        mp_ids=["mp-149"]
    )

    client.submit_reference(
        "10.1038/nphys1170", mp_ids=["mp-149"], chemical_systems=["O-Si"]
    )

    # payload is validated against the Reference schema before submission
    assert client._is_valid_payload.call_args.args[0] == "Reference"

    client.references.createReference.assert_called_once()
    payload = client.references.createReference.call_args.kwargs["reference"]
    assert set(payload) == {"doi", "mp_ids", "chemical_systems"}
    assert payload["doi"] == "10.1038/nphys1170"
    assert payload["mp_ids"] == ["mp-149"]
    assert payload["chemical_systems"] == ["O-Si"]


@pytest.mark.parametrize("use_document_model", [True, False])
def test_submit_reference_return_shape(client, use_document_model):
    client.use_document_model = use_document_model
    client.references.createReference.return_value.result.return_value = _ref(
        mp_ids=["mp-149"], contributed_by="persson-group:someone"
    )

    result = client.submit_reference("10.1038/nphys1170", mp_ids=["mp-149"])

    # server-assigned contributed_by is returned to the caller even though it
    # was never part of the submitted payload
    assert result["contributed_by"] == "persson-group:someone"
    assert result["doi"] == "10.1038/nphys1170"
    if use_document_model:
        assert isinstance(result, BaseModel) and not isinstance(result, dict)
    else:
        assert isinstance(result, dict) and not isinstance(result, BaseModel)


def test_submit_reference_raises_on_error_payload(client):
    # a write without admin/persson-group auth comes back as an error payload
    client.references.createReference.return_value.result.return_value = {
        "error": "Forbidden"
    }
    with pytest.raises(MPContribsClientError, match="Forbidden"):
        client.submit_reference("10.1038/nphys1170", mp_ids=["mp-149"])


def test_submit_reference_returns_server_merged_document(client):
    # resubmitting an existing DOI: the server unions and returns the result;
    # the client surfaces that server state verbatim
    client.references.createReference.return_value.result.return_value = _ref(
        mp_ids=["mp-149", "mp-555"], chemical_systems=["Li-O"]
    )
    result = client.submit_reference("10.1038/nphys1170", mp_ids=["mp-555"])
    assert result["mp_ids"] == ["mp-149", "mp-555"]
    assert result["chemical_systems"] == ["Li-O"]


# --------------------------------------------------------------------------
# query_references
# --------------------------------------------------------------------------


def test_query_references_single_page(client):
    client.references.queryReferences.return_value.result.return_value = {
        "total_count": 2,
        "total_pages": 1,
        "data": [_ref(_id="r1"), _ref(doi="10.1/x", _id="r2")],
    }
    result = client.query_references()
    assert [r["id"] for r in result] == ["r1", "r2"]


@pytest.mark.parametrize("use_document_model", [True, False])
def test_query_references_single_page_return_shape(client, use_document_model):
    client.use_document_model = use_document_model
    client.references.queryReferences.return_value.result.return_value = {
        "total_count": 1,
        "total_pages": 1,
        "data": [_ref(_id="r1")],
    }
    (result,) = client.query_references()
    if use_document_model:
        assert isinstance(result, BaseModel) and not isinstance(result, dict)
    else:
        assert isinstance(result, dict) and not isinstance(result, BaseModel)


def test_query_references_forwards_fields_and_sort(client):
    client.references.queryReferences.return_value.result.return_value = {
        "total_count": 0,
        "total_pages": 1,
        "data": [],
    }
    client.query_references(
        query={"doi": "10.1038/nphys1170"}, fields=["doi", "mp_ids"], sort="-doi"
    )
    kwargs = client.references.queryReferences.call_args.kwargs
    assert kwargs["doi"] == "10.1038/nphys1170"
    assert kwargs["_fields"] == ["doi", "mp_ids"]
    assert kwargs["_sort"] == "-doi"


def test_query_references_does_not_mutate_caller_query(client):
    client.references.queryReferences.return_value.result.return_value = {
        "total_count": 0,
        "total_pages": 1,
        "data": [],
    }
    original = {"mp_ids__in": ["mp-149", "mp-555"]}
    client.query_references(query=original, fields=["doi"])
    assert original == {"mp_ids__in": ["mp-149", "mp-555"]}


def test_query_references_empty_result(client):
    client.references.queryReferences.return_value.result.return_value = {
        "total_count": 0,
        "total_pages": 0,
        "data": [],
    }
    assert client.query_references() == []


def test_query_references_paginates_and_joins_list_params(client, monkeypatch):
    page1 = [_ref(_id="r1"), _ref(_id="r2")]
    page2 = [_ref(_id="r3")]
    page3 = [_ref(_id="r4")]
    client.references.queryReferences.return_value.result.return_value = {
        "total_count": 4,
        "total_pages": 3,
        "data": list(page1),  # the method extends this list in place
    }
    monkeypatch.setattr(
        client, "_get_future", MagicMock(side_effect=lambda i, q, rel_url: (i, q))
    )
    monkeypatch.setattr(
        cc,
        "_run_futures",
        lambda futures, **kw: {
            0: {"result": {"data": page2}},
            1: {"result": {"data": page3}},
        },
    )

    result = client.query_references(fields=["doi", "mp_ids"])

    # every page concatenated, in order
    assert [r["id"] for r in result] == ["r1", "r2", "r3", "r4"]

    # one follow-up request per remaining page, against the references resource
    assert client._get_future.call_count == 2
    pages, joined_fields, rel_urls = set(), set(), set()
    for call in client._get_future.call_args_list:
        _, q = call.args
        rel_urls.add(call.kwargs["rel_url"])
        pages.add(q["page"])
        joined_fields.add(q["_fields"])
    assert pages == {2, 3}
    assert rel_urls == {"references"}
    # list-valued params are comma-joined for the raw follow-up requests
    assert joined_fields == {"doi,mp_ids"}


def test_query_references_explicit_page_skips_fan_out(client, monkeypatch):
    client.references.queryReferences.return_value.result.return_value = {
        "total_count": 10,
        "total_pages": 5,
        "data": [_ref(_id="r1")],
    }
    run_futures = MagicMock()
    monkeypatch.setattr(cc, "_run_futures", run_futures)

    result = client.query_references(query={"page": 2})

    assert [r["id"] for r in result] == ["r1"]
    run_futures.assert_not_called()  # caller asked for a single explicit page
