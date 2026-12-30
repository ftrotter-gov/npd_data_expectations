"""
Pharmacy organizations: can a directory user find them and reach them?

Companion to NPDV-434 (validate_pharmacy_nppes_match.py), which asks whether every
NPPES pharmacy is in the NPD. These three ask what the NPD says about the pharmacies
that are there:

1. Can a user tell that the organization is a pharmacy (a NUCC 3336* code)?
2. Is there any way to contact it (phone, fax or endpoint)?
3. Does it list an electronic endpoint (FHIR or Direct)?

A missing endpoint is not always an error. Prescriptions usually travel over NCPDP
SCRIPT networks and are routed by NCPDP Provider ID, not by a FHIR base URL. That is
why test 2 is separate from test 3: when no endpoint is listed, the NPI, address,
phone and fax are what an application can still use.

Which organizations count as pharmacies:
- the NPIs in `nppes_pharmacy_org`, when load_nppes_pharmacy.py has loaded it; else
- active provider organizations whose name contains "pharmac" or the word "drug". This is an
  approximation. It misses pharmacies named only for their owner and can include a
  few organizations that are not pharmacies. Every message says which one was used.
"""
from src.utils.inlaw import InLaw

PHARMACY_PREFIX = "3336"  # NUCC Pharmacy grouping
NAME_PATTERN = r"pharmac|\bdrugs?\b"


# A provider organization's own record carries one NPI. Reading it from the list avoids
# UNNEST, which copies a whole resource once per identifier and can exhaust memory.
_OWN_NPI = """
    json_extract_string(
        list_filter(
            json_extract(resource, '$.identifier[*]'),
            lambda i: json_extract_string(i, '$.system') LIKE '%/npi'
                   OR json_extract_string(i, '$.system') LIKE '%/us-npi'
        )[1],
        '$.value'
    )
"""


def _pharmacy_cohort(engine):
    """Return (sql selecting the pharmacy organizations, how they were identified)."""
    tables = InLaw.to_gx_dataframe(
        "SELECT COUNT(*) AS n FROM information_schema.tables "
        "WHERE table_name = 'nppes_pharmacy_org'",
        engine,
    ).active_batch.data.dataframe
    loaded = False
    if int(tables["n"].iloc[0]) > 0:
        rows = InLaw.to_gx_dataframe(
            "SELECT COUNT(*) AS n FROM nppes_pharmacy_org", engine
        ).active_batch.data.dataframe
        loaded = int(rows["n"].iloc[0]) > 0

    if loaded:
        rule = f"{_OWN_NPI} IN (SELECT CAST(npi AS VARCHAR) FROM nppes_pharmacy_org)"
        how = "pharmacies identified by NPPES taxonomy"
    else:
        rule = (
            "regexp_matches(lower(json_extract_string(resource, '$.name')), "
            f"'{NAME_PATTERN}')"
        )
        how = "pharmacies identified by name, an approximation"

    # `prov` keeps the organization's own record. A parent grouped by tax ID has no
    # type and carries the NPIs of every child, so it would be counted by mistake.
    sql = f"""
        SELECT resource
        FROM fhir_resources
        WHERE json_extract_string(resource, '$.resourceType') = 'Organization'
          AND json_extract_string(resource, '$.active') = 'true'
          AND list_contains(json_extract_string(resource, '$.type[*].coding[*].code'), 'prov')
          AND {rule}
    """
    return sql, how


def _check_share(engine, sql, how, minimum, what):
    """Pass when at least `minimum` of the cohort is counted in `matching`."""
    gx_df = InLaw.to_gx_dataframe(sql, engine)
    df = gx_df.active_batch.data.dataframe
    total = int(df["total"].iloc[0])
    # Control: an empty cohort means the test could not look, not that all is well.
    if total == 0:
        return f"No active pharmacy organizations found, so this could not be tested ({how})"
    result = gx_df.expect_column_values_to_be_between(
        column="share", min_value=minimum, max_value=1.0
    )
    if result.success:
        return True
    matching = int(df["matching"].iloc[0])
    return (
        f"{matching}/{total} ({matching / total:.1%}) pharmacy organizations {what}, "
        f"below the minimum {minimum:.1%} ({how})"
    )


class ValidatePharmacyOrgsHaveTaxonomyCode(InLaw):
    """A pharmacy should be identifiable as one from its Organization resource."""

    title = "Pharmacy organizations should carry a NUCC pharmacy taxonomy code (3336*)"

    @staticmethod
    def run(engine, config: dict | None = None):
        if config is None:
            return "SKIPPED: No config provided"

        # 95% allows for organizations with more than one line of business.
        minimum = config.get("min_percent_pharmacy_with_taxonomy", 0.95)
        cohort, how = _pharmacy_cohort(engine)
        sql = f"""
            WITH pharmacy AS ({cohort}),
            flagged AS (
                SELECT len(list_filter(
                    json_extract_string(resource, '$.type[*].coding[*].code'),
                    lambda c: c LIKE '{PHARMACY_PREFIX}%'
                )) > 0 AS ok
                FROM pharmacy
            )
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE ok) AS matching,
                   COUNT(*) FILTER (WHERE ok) / NULLIF(COUNT(*), 0) AS share
            FROM flagged
        """
        return _check_share(engine, sql, how, minimum, "carry a 3336* taxonomy code")


# Endpoints that exist in the directory and are active.
_LIVE_ENDPOINTS = """
    SELECT json_extract_string(resource, '$.id') AS endpoint_id,
           regexp_extract(
               json_extract_string(resource, '$.managingOrganization.reference'), '[^/]+$'
           ) AS owner_id
    FROM fhir_resources
    WHERE json_extract_string(resource, '$.resourceType') = 'Endpoint'
      AND json_extract_string(resource, '$.status') = 'active'
"""


def _reach_sql(cohort, condition):
    """Share of the cohort meeting `condition` over has_endpoint and has_phone_or_fax."""
    return f"""
        WITH pharmacy AS ({cohort}),
        live AS ({_LIVE_ENDPOINTS}),
        listed AS (
            SELECT json_extract_string(resource, '$.id') AS org_id,
                   regexp_extract(
                       unnest(json_extract_string(resource, '$.endpoint[*].reference')), '[^/]+$'
                   ) AS endpoint_id
            FROM pharmacy
        ),
        -- the link can be recorded on the organization or on the endpoint
        reachable AS (
            SELECT l.org_id FROM listed AS l JOIN live USING (endpoint_id)
            UNION
            SELECT owner_id FROM live WHERE owner_id IS NOT NULL
        ),
        flagged AS (
            SELECT json_extract_string(resource, '$.id') IN (SELECT org_id FROM reachable)
                       AS has_endpoint,
                   list_has_any(
                       json_extract_string(resource, '$.telecom[*].system'), ['phone', 'fax']
                   ) AS has_phone_or_fax
            FROM pharmacy
        )
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE {condition}) AS matching,
               COUNT(*) FILTER (WHERE {condition}) / NULLIF(COUNT(*), 0) AS share
        FROM flagged
    """


class ValidatePharmacyOrgsHaveContactPath(InLaw):
    """When no endpoint is listed, a phone or fax number is the fallback."""

    title = "Pharmacy organizations should list a phone, a fax or an active endpoint"

    @staticmethod
    def run(engine, config: dict | None = None):
        if config is None:
            return "SKIPPED: No config provided"

        minimum = config.get("min_percent_pharmacy_with_contact", 0.95)
        cohort, how = _pharmacy_cohort(engine)
        sql = _reach_sql(cohort, "has_endpoint OR has_phone_or_fax")
        return _check_share(
            engine, sql, how, minimum, "list a phone, a fax or an active endpoint"
        )


class ValidatePharmacyOrgsHaveEndpoint(InLaw):
    """Share of pharmacies with a FHIR or Direct endpoint in the directory."""

    title = "Pharmacy organizations should list an active FHIR or Direct endpoint"

    @staticmethod
    def run(engine, config: dict | None = None):
        if config is None:
            return "SKIPPED: No config provided"

        # 5% is a starting point so progress is visible, not a standard. Raise it as
        # pharmacy endpoints are added.
        minimum = config.get("min_percent_pharmacy_with_endpoint", 0.05)
        cohort, how = _pharmacy_cohort(engine)
        sql = _reach_sql(cohort, "has_endpoint")
        return _check_share(engine, sql, how, minimum, "list an active endpoint")
