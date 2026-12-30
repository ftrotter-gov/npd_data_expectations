"""
Endpoint Ownership Validation (FHIR endpoints)

Implements the first half of "Endpoint Ownership Validation" in
AI_Instructions/OtherTests.md: every endpoint should have a clear owner.

An endpoint has an owner when either side records the link:
- Endpoint.managingOrganization is present, or
- another resource (Organization, InsurancePlan, PractitionerRole, Location,
  OrganizationAffiliation) lists it in its `endpoint` element.

Only FHIR endpoints are counted. Direct addresses are far more numerous and are
usually tied to a person through PractitionerRole, so mixing the two would hide the
FHIR result. The test does not check that the owner resource exists.
"""
from src.utils.inlaw import InLaw


class ValidateFhirEndpointsHaveOwner(InLaw):
    """An application that finds a FHIR base URL should be able to tell whose it is."""

    title = "Active FHIR endpoints should be linked to an owner"

    @staticmethod
    def run(engine, config: dict | None = None):
        if config is None:
            return "SKIPPED: No config provided"

        minimum = config.get("min_percent_fhir_endpoints_with_owner", 0.95)
        sql = """
            WITH fhir_endpoint AS (
                SELECT json_extract_string(resource, '$.id') AS endpoint_id,
                       json_extract_string(resource, '$.managingOrganization.reference')
                           IS NOT NULL AS names_owner
                FROM fhir_resources
                WHERE json_extract_string(resource, '$.resourceType') = 'Endpoint'
                  AND json_extract_string(resource, '$.status') = 'active'
                  AND COALESCE(
                          json_extract_string(resource, '$.connectionType.code'),
                          json_extract_string(resource, '$.connectionType.coding[0].code')
                      ) LIKE '%fhir%'
            ),
            claimed AS (
                SELECT DISTINCT regexp_extract(
                    unnest(json_extract_string(resource, '$.endpoint[*].reference')), '[^/]+$'
                ) AS endpoint_id
                FROM fhir_resources
                WHERE json_extract_string(resource, '$.resourceType') IN (
                    'Organization', 'InsurancePlan', 'PractitionerRole',
                    'Location', 'OrganizationAffiliation'
                )
            ),
            flagged AS (
                SELECT e.names_owner OR c.endpoint_id IS NOT NULL AS has_owner
                FROM fhir_endpoint AS e LEFT JOIN claimed AS c USING (endpoint_id)
            )
            SELECT COUNT(*) AS total,
                   COUNT(*) FILTER (WHERE has_owner) AS matching,
                   COUNT(*) FILTER (WHERE has_owner) / NULLIF(COUNT(*), 0) AS share
            FROM flagged
        """
        gx_df = InLaw.to_gx_dataframe(sql, engine)
        df = gx_df.active_batch.data.dataframe
        total = int(df["total"].iloc[0])
        # Control: no FHIR endpoints means the test could not look.
        if total == 0:
            return "No active FHIR endpoints found, so ownership could not be tested"

        result = gx_df.expect_column_values_to_be_between(
            column="share", min_value=minimum, max_value=1.0
        )
        if result.success:
            return True
        matching = int(df["matching"].iloc[0])
        return (
            f"{matching}/{total} ({matching / total:.1%}) active FHIR endpoints have an "
            f"owner, below the minimum {minimum:.1%}"
        )
