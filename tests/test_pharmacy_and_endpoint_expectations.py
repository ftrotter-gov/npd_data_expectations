"""Unit tests for the pharmacy and endpoint-owner expectations.

They run on a few synthetic FHIR resources in a temporary DuckDB, so they need no
NPD download. Every name, NPI and URL below is made up.
"""
import json

import duckdb
import pytest
from sqlalchemy import create_engine

from endpoint_expectations.validate_fhir_endpoint_owner import (
    ValidateFhirEndpointsHaveOwner,
)
from organization_expectations.validate_pharmacy_organizations import (
    ValidatePharmacyOrgsHaveContactPath,
    ValidatePharmacyOrgsHaveEndpoint,
    ValidatePharmacyOrgsHaveTaxonomyCode,
)

NPI_SYSTEM = "http://terminology.hl7.org/NamingSystem/npi"


def org(npi, name, code=None, telecom=(), endpoints=(), active=True):
    codings = [{"code": "prov"}] + ([{"code": code}] if code else [])
    return {
        "resourceType": "Organization",
        "id": npi,
        "active": active,
        "identifier": [{"system": NPI_SYSTEM, "value": npi}],
        "type": [{"coding": codings}],
        "name": name,
        "telecom": [{"system": s, "value": "5555550100"} for s in telecom],
        "endpoint": [{"reference": f"Endpoint/{e}"} for e in endpoints],
    }


def endpoint(eid, code="hl7-fhir-rest", owner=None, status="active"):
    resource = {
        "resourceType": "Endpoint",
        "id": eid,
        "status": status,
        "connectionType": {"code": code},
        "address": f"https://fhir.example.org/{eid}",
    }
    if owner:
        resource["managingOrganization"] = {"reference": f"Organization/{owner}"}
    return resource


@pytest.fixture
def engine_for(tmp_path):
    def build(resources, nppes_npis=None):
        path = tmp_path / "npd.duckdb"
        con = duckdb.connect(str(path))
        con.execute("CREATE TABLE fhir_resources (id BIGINT, resource JSON)")
        for i, resource in enumerate(resources):
            con.execute("INSERT INTO fhir_resources VALUES (?, ?)", [i, json.dumps(resource)])
        if nppes_npis is not None:
            con.execute("CREATE TABLE nppes_pharmacy_org (npi VARCHAR)")
            for npi in nppes_npis:
                con.execute("INSERT INTO nppes_pharmacy_org VALUES (?)", [npi])
        con.close()
        return create_engine(f"duckdb:///{path}")

    return build


# -- pharmacy taxonomy code ---------------------------------------------------

def test_pharmacies_with_a_pharmacy_code_pass(engine_for):
    engine = engine_for([org("1", "Main Street Pharmacy", code="3336C0003X")])
    assert ValidatePharmacyOrgsHaveTaxonomyCode.run(engine, {}) is True


def test_pharmacies_typed_only_as_provider_fail_and_name_the_cohort(engine_for):
    engine = engine_for([org("1", "Main Street Pharmacy"), org("2", "Hill Clinic")])
    result = ValidatePharmacyOrgsHaveTaxonomyCode.run(engine, {})
    assert "0/1" in result
    assert "name" in result


def test_the_nppes_table_defines_the_cohort_when_it_is_loaded(engine_for):
    # The second pharmacy has no telling name. Only NPPES knows what it is.
    engine = engine_for(
        [org("1", "Main Street Pharmacy", code="3336C0003X"), org("2", "Acme Holdings LLC")],
        nppes_npis=["1", "2"],
    )
    result = ValidatePharmacyOrgsHaveTaxonomyCode.run(engine, {})
    assert "1/2" in result
    assert "NPPES" in result


def test_no_pharmacy_found_is_a_failure_not_a_pass(engine_for):
    engine = engine_for([org("1", "Hill Clinic")])
    for expectation in (
        ValidatePharmacyOrgsHaveTaxonomyCode,
        ValidatePharmacyOrgsHaveContactPath,
        ValidatePharmacyOrgsHaveEndpoint,
    ):
        assert "No active pharmacy" in expectation.run(engine, {})


def test_inactive_pharmacies_are_left_out(engine_for):
    engine = engine_for([
        org("1", "Main Street Pharmacy", code="3336C0003X"),
        org("2", "Closed Pharmacy", active=False),
    ])
    assert ValidatePharmacyOrgsHaveTaxonomyCode.run(engine, {}) is True


@pytest.mark.parametrize("nppes_npis", [None, ["1", "2"]])
def test_a_parent_grouped_by_tax_id_is_not_a_pharmacy(engine_for, nppes_npis):
    # Parents have no type and carry the NPIs of their children.
    parent = org("ein-group", "Pharmacy Holdings")
    parent["type"] = []
    parent["identifier"] = [{"system": NPI_SYSTEM, "value": n} for n in ("1", "2")]
    engine = engine_for(
        [org("1", "Main Street Pharmacy", code="3336C0003X"), parent], nppes_npis=nppes_npis
    )
    assert ValidatePharmacyOrgsHaveTaxonomyCode.run(engine, {}) is True


# -- pharmacy contact path and endpoint ---------------------------------------

@pytest.mark.parametrize("kwargs", [
    {"telecom": ["phone"]},
    {"telecom": ["fax"]},
    {"endpoints": ["e1"]},
])
def test_a_phone_a_fax_or_an_endpoint_is_a_contact_path(engine_for, kwargs):
    engine = engine_for([org("1", "Main Street Pharmacy", **kwargs), endpoint("e1")])
    assert ValidatePharmacyOrgsHaveContactPath.run(engine, {}) is True


def test_a_pharmacy_with_no_contact_path_fails(engine_for):
    engine = engine_for([org("1", "Main Street Pharmacy")])
    assert "0/1" in ValidatePharmacyOrgsHaveContactPath.run(engine, {})


def test_an_endpoint_counts_from_either_side_of_the_link(engine_for):
    engine = engine_for([
        org("1", "Main Street Pharmacy", endpoints=["e1"]),
        org("2", "Oak Pharmacy"),
        endpoint("e1", code="direct-project"),
        endpoint("e2", owner="2"),
    ])
    assert ValidatePharmacyOrgsHaveEndpoint.run(engine, {"min_percent_pharmacy_with_endpoint": 1.0}) is True


def test_a_dangling_or_inactive_endpoint_does_not_count(engine_for):
    engine = engine_for([
        org("1", "Main Street Pharmacy", endpoints=["missing"]),
        org("2", "Oak Pharmacy", endpoints=["off"]),
        endpoint("off", status="off"),
    ])
    assert "0/2" in ValidatePharmacyOrgsHaveEndpoint.run(engine, {})


# -- endpoint owner -----------------------------------------------------------

def test_an_owner_counts_from_either_side_of_the_link(engine_for):
    engine = engine_for([
        endpoint("e1", owner="1"),
        endpoint("e2"),
        endpoint("e3"),
        org("1", "Hill Clinic", endpoints=["e2"]),
        {"resourceType": "InsurancePlan", "id": "p", "endpoint": [{"reference": "Endpoint/e3"}]},
    ])
    assert ValidateFhirEndpointsHaveOwner.run(engine, {"min_percent_fhir_endpoints_with_owner": 1.0}) is True


def test_an_endpoint_nobody_claims_fails(engine_for):
    engine = engine_for([endpoint("e1", owner="1"), endpoint("e2")])
    assert "1/2" in ValidateFhirEndpointsHaveOwner.run(engine, {})


def test_direct_addresses_are_not_counted_as_fhir_endpoints(engine_for):
    engine = engine_for([endpoint("e1", owner="1"), endpoint("d1", code="direct-project")])
    assert ValidateFhirEndpointsHaveOwner.run(engine, {}) is True


def test_no_fhir_endpoint_at_all_is_a_failure_not_a_pass(engine_for):
    engine = engine_for([endpoint("d1", code="direct-project")])
    assert "No active FHIR" in ValidateFhirEndpointsHaveOwner.run(engine, {})


@pytest.mark.parametrize("expectation", [
    ValidatePharmacyOrgsHaveTaxonomyCode,
    ValidatePharmacyOrgsHaveContactPath,
    ValidatePharmacyOrgsHaveEndpoint,
    ValidateFhirEndpointsHaveOwner,
])
def test_no_config_is_skipped(expectation):
    assert expectation.run(None, None).startswith("SKIPPED")
