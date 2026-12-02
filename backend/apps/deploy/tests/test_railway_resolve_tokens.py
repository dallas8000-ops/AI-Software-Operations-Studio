from __future__ import annotations

from unittest.mock import patch

from django.test import SimpleTestCase

from apps.deploy import railway_resolve as resolve

PROJECT_NODE = {
    "id": "proj-1",
    "name": "hearty-enjoyment",
    "services": {
        "edges": [
            {
                "node": {
                    "id": "svc-1",
                    "name": "Kistie-Store",
                    "serviceInstances": {
                        "edges": [
                            {
                                "node": {
                                    "domains": {
                                        "serviceDomains": [{"domain": "kistie-store-production.up.railway.app"}],
                                        "customDomains": [],
                                    }
                                }
                            }
                        ]
                    },
                }
            }
        ]
    },
}


class FakeRailway:
    """Stands in for Railway's API: a workspace token lists projects at the root, an account token via `me`."""

    def __init__(self, root_edges, workspaces=None, me_error: Exception | None = None):
        self.root_edges = root_edges
        self.workspaces = workspaces or []
        self.me_error = me_error
        self.queries: list[str] = []

    def __call__(self, token, query, variables=None):
        self.queries.append(query)
        if "me {" in query:
            if self.me_error:
                raise self.me_error
            return {"me": {"workspaces": self.workspaces}}
        return {"projects": {"edges": self.root_edges}}


def workspace_token_api():
    return FakeRailway([{"node": PROJECT_NODE}])


def account_token_api():
    return FakeRailway([], workspaces=[{"projects": {"edges": [{"node": PROJECT_NODE}]}}])


class ProjectListingTests(SimpleTestCase):
    def test_workspace_token_lists_projects_at_the_root_without_asking_for_the_account(self):
        api = workspace_token_api()
        with patch.object(resolve, "_railway_gql", api):
            rows = resolve._list_railway_projects_with_domains("token")
        self.assertEqual([r["id"] for r in rows], ["proj-1"])
        self.assertFalse(any("me {" in q for q in api.queries))

    def test_account_token_finds_its_projects_through_its_workspaces(self):
        with patch.object(resolve, "_railway_gql", account_token_api()):
            rows = resolve._list_railway_projects_with_domains("token")
        self.assertEqual(rows[0]["services"][0]["domains"], ["kistie-store-production.up.railway.app"])

    def test_account_token_can_resolve_a_service_from_its_public_host(self):
        with patch.object(resolve, "_railway_gql", account_token_api()):
            found = resolve.resolve_railway_service_by_host("token", "kistie-store-production.up.railway.app")
        self.assertEqual(found, ("proj-1", "svc-1"))

    def test_plain_project_list_also_works_for_account_tokens(self):
        with patch.object(resolve, "_railway_gql", account_token_api()):
            self.assertEqual(resolve._list_railway_projects("token"), [{"id": "proj-1", "name": "hearty-enjoyment"}])

    def test_a_token_that_sees_nothing_yields_no_projects(self):
        api = FakeRailway([], me_error=RuntimeError("Not Authorized"))
        with patch.object(resolve, "_railway_gql", api):
            self.assertEqual(resolve._list_railway_projects_with_domains("token"), [])
            self.assertEqual(resolve._list_railway_projects("token"), [])
