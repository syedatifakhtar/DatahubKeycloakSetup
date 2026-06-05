#!/usr/bin/env python3
"""Functional integration tests for the DataHub + Keycloak setup.

Verifies, against a running cluster (with `make forward` port-forwards up):
  * the seed script is idempotent (re-running creates nothing new, exits clean);
  * the seeded domains / data products / datasets / edit-only policies are present;
  * Keycloak identity brokering yields the right group claim per domain realm;
  * the edit-only access model is enforced end-to-end (own-domain edit allowed,
    cross-domain edit denied) for each brokered domain user;
  * a platform admin (pa-user) can mint a personal access token and use it to
    create/delete domains, yet is not a DataHub admin (no policy/identity mgmt).

This test file itself uses only the standard library, but it shells out to the seed
script (which needs PyYAML), so run it through the uv-managed env:
    make integration            # or: uv run python tests/test_integration.py
"""
import base64
import hashlib
import http.cookiejar
import json
import os
import re
import secrets
import subprocess
import sys
import time
import unittest
import urllib.parse
import urllib.request

FE = os.environ.get("DATAHUB_FRONTEND", "http://localhost:9002").rstrip("/")
GMS = os.environ.get("DATAHUB_GMS", "http://localhost:8090").rstrip("/")
KC = os.environ.get("KC", "http://localhost:8085").rstrip("/")
ADMIN_USER = os.environ.get("DATAHUB_USER", "datahub")
ADMIN_PASS = os.environ.get("DATAHUB_PASS", "datahub")

REALM = "datahub"
CLIENT_ID = "datahub"
CLIENT_SECRET = "J9kVc2pXq7mNbR4tLw8sZ3yHf6dG1aE"
REDIRECT_URI = f"{FE}/callback/oidc"

# Platform admin: a native datahub-realm user in the platform-admins group. Logs in via
# direct (non-brokered) SSO; JIT-provisions to this email-based corpuser URN.
PA_USER = "pa-user"
PA_PASS = "password"
PA_URN = "urn:li:corpuser:pa-user@example.com"

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SEED = os.path.join(REPO_ROOT, "manifests", "datahub", "seed_datahub.py")

EXPECTED_DOMAINS = {"marketing", "analytics"}
EXPECTED_PRODUCTS = {"campaign-performance", "lead-funnel", "product-analytics", "user-engagement"}
MKT_DS = "urn:li:dataset:(urn:li:dataPlatform:snowflake,marketing_db.campaigns,PROD)"
ANA_DS = "urn:li:dataset:(urn:li:dataPlatform:snowflake,analytics_db.events,PROD)"
EXPECTED_POLICIES = {
    "Marketing - edit own domain",
    "Analytics - edit own domain",
    "Platform Admins - edit all domains",
    "Platform Admins - manage domains",
}


# --------------------------------------------------------------------------- helpers

def _b64url(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class _ReachedCallback(Exception):
    pass


class _StopAtCallback(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if newurl.startswith(REDIRECT_URI):
            raise _ReachedCallback(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _LaxPolicy(http.cookiejar.DefaultCookiePolicy):
    # Keycloak sets Secure;SameSite=None cookies; browsers send these over the
    # http://localhost secure context but Python's default policy won't. Relax it.
    def return_ok_secure(self, cookie, request):
        return True


def _opener(stop_at_callback=False):
    cj = http.cookiejar.CookieJar(_LaxPolicy())
    handlers = [urllib.request.HTTPCookieProcessor(cj)]
    if stop_at_callback:
        handlers.append(_StopAtCallback())
    return urllib.request.build_opener(*handlers), cj


def _forms(html):
    out = []
    for fm in re.finditer(r"<form\b[^>]*>(.*?)</form>", html, re.S | re.I):
        am = re.search(r'action="([^"]+)"', fm.group(0))
        if not am:
            continue
        action = am.group(1).replace("&amp;", "&")
        inputs = {}
        for im in re.finditer(r'<input\b[^>]*name="([^"]+)"[^>]*?(?:value="([^"]*)")?[^>]*>', fm.group(1)):
            inputs[im.group(1)] = (im.group(2) or "").replace("&amp;", "&")
        out.append((action, inputs))
    return out


def _login_form(html):
    for action, inputs in _forms(html):
        if "username" in inputs or "password" in inputs or "login-actions" in action:
            return action, inputs
    f = _forms(html)
    return f[0] if f else (None, {})


def _get(op, url):
    r = op.open(urllib.request.Request(url), timeout=30)
    return r.geturl(), r.read().decode("utf-8", "replace")


def _post(op, url, fields):
    r = op.open(urllib.request.Request(
        url, data=urllib.parse.urlencode(fields).encode(),
        headers={"Content-Type": "application/x-www-form-urlencoded"}), timeout=30)
    return r.geturl(), r.read().decode("utf-8", "replace")


def admin_session():
    op, _ = _opener()
    op.open(urllib.request.Request(
        f"{FE}/logIn", data=json.dumps({"username": ADMIN_USER, "password": ADMIN_PASS}).encode(),
        headers={"Content-Type": "application/json"}), timeout=30).read()
    return op


def gql(op, query, variables=None):
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    r = op.open(urllib.request.Request(
        f"{FE}/api/graphql", data=body, headers={"Content-Type": "application/json"}), timeout=30)
    return json.loads(r.read())


def brokered_id_token_groups(idp_alias, username, password):
    """Brokered login via kc_idp_hint, stop at the callback, exchange the code, and
    return the `groups` claim from the decoded id_token."""
    op, _ = _opener(stop_at_callback=True)
    verifier = _b64url(secrets.token_bytes(40))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    params = {
        "client_id": CLIENT_ID, "redirect_uri": REDIRECT_URI, "response_type": "code",
        "scope": "openid profile email", "state": secrets.token_hex(8),
        "nonce": secrets.token_hex(8), "code_challenge": challenge,
        "code_challenge_method": "S256", "kc_idp_hint": idp_alias,
    }
    auth_url = f"{KC}/realms/{REALM}/protocol/openid-connect/auth?" + urllib.parse.urlencode(params)
    captured = None
    try:
        _, html = _get(op, auth_url)
        action, hidden = _login_form(html)
        assert action, "no source-realm login form"
        _, page = _post(op, action, {**hidden, "username": username, "password": password, "credentialId": ""})
        for _ in range(4):
            action2, hidden2 = _login_form(page)
            if not action2:
                break
            _, page = _post(op, action2, hidden2)
    except _ReachedCallback as exc:
        captured = str(exc)
    assert captured, f"{username}: never reached callback"
    code = urllib.parse.parse_qs(urllib.parse.urlparse(captured).query).get("code", [None])[0]
    assert code, f"{username}: callback had no code"
    tok_body = urllib.parse.urlencode({
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
        "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "code_verifier": verifier,
    }).encode()
    tok = json.loads(urllib.request.urlopen(urllib.request.Request(
        f"{KC}/realms/{REALM}/protocol/openid-connect/token", data=tok_body,
        headers={"Content-Type": "application/x-www-form-urlencoded"}), timeout=30).read())
    payload = tok["id_token"].split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload)).get("groups")


def brokered_login_to_datahub(idp_alias, username, password):
    """Full DataHub SSO login through a domain realm; returns an authenticated opener
    (DataHub did the code exchange, JIT-provisioned the user, set the session cookie)."""
    op, cj = _opener()
    _, html = _get(op, f"{FE}/sso")
    m = re.search(r'href="(/realms/datahub/broker/%s/login\?[^"]+)"' % re.escape(idp_alias), html)
    assert m, f"broker link for {idp_alias} not found on datahub login page"
    url, html = _get(op, KC + m.group(1).replace("&amp;", "&"))
    action, hidden = _login_form(html)
    assert action, f"{username}: no source-realm login form"
    url, html = _post(op, action, {**hidden, "username": username, "password": password, "credentialId": ""})
    for _ in range(4):
        if url.startswith(FE):
            break
        action, hidden = _login_form(html)
        if not action:
            break
        url, html = _post(op, action, hidden)
    names = {c.name for c in cj}
    assert {"PLAY_SESSION", "actor"} & names, f"{username}: no DataHub session cookie (cookies={names})"
    return op


def sso_login_to_datahub(username, password):
    """Direct (non-brokered) DataHub SSO login against the datahub realm; returns an
    authenticated opener. JIT-provisions a native datahub-realm user (e.g. pa-user)
    into their datahub-realm groups (platform-admins) on first login."""
    op, cj = _opener()
    url, html = _get(op, f"{FE}/sso")  # follows the redirect to the datahub-realm login page
    action, hidden = _login_form(html)
    assert action, f"{username}: no datahub-realm login form"
    url, html = _post(op, action, {**hidden, "username": username, "password": password, "credentialId": ""})
    for _ in range(4):
        if url.startswith(FE):
            break
        action, hidden = _login_form(html)
        if not action:
            break
        url, html = _post(op, action, hidden)
    names = {c.name for c in cj}
    assert {"PLAY_SESSION", "actor"} & names, f"{username}: no DataHub session cookie (cookies={names})"
    return op


def mint_pat(op, actor_urn, name):
    """Mint a personal access token for `actor_urn` using the (cookie-authenticated)
    session in `op`. The session's user must hold GENERATE_PERSONAL_ACCESS_TOKENS."""
    res = gql(op, "mutation($i:CreateAccessTokenInput!){ createAccessToken(input:$i){ accessToken } }",
              {"i": {"type": "PERSONAL", "actorUrn": actor_urn, "duration": "ONE_HOUR", "name": name}})
    errs = res.get("errors") or []
    assert not errs, f"mint PAT for {actor_urn} failed: {errs}"
    return res["data"]["createAccessToken"]["accessToken"]


def gql_bearer(token, query, variables=None):
    """GraphQL against GMS directly, authenticated with a PAT bearer token (the
    programmatic-access path, distinct from the frontend cookie session)."""
    body = json.dumps({"query": query, "variables": variables or {}}).encode()
    r = urllib.request.urlopen(urllib.request.Request(
        f"{GMS}/api/graphql", data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"}), timeout=30)
    return json.loads(r.read())


def _me_with_token(token):
    res = gql_bearer(token, "query{ me{ corpUser{ urn } platformPrivileges{ "
                            "managePolicies manageIdentities manageDomains createDomains "
                            "generatePersonalAccessTokens } } }")
    return (res.get("data") or {}).get("me") or {}


def _get_editable_desc(op, urn):
    d = gql(op, "query($u:String!){ dataset(urn:$u){ editableProperties{ description } } }", {"u": urn})
    return ((d.get("data") or {}).get("dataset") or {}).get("editableProperties", {}) or {}


def _try_edit(op, urn, desc):
    res = gql(op, "mutation($u:String!,$d:String!){ updateDescription(input:{resourceUrn:$u,description:$d}) }",
              {"u": urn, "d": desc})
    errs = res.get("errors") or []
    allowed = (res.get("data") or {}).get("updateDescription") is True and not errs
    return allowed, (errs[0]["message"] if errs else "ok")


# --------------------------------------------------------------------------- tests

class SeedAndCatalogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.op = admin_session()

    def _count_domains(self):
        data = gql(self.op, "query{ listDomains(input:{start:0,count:100}){ total } }")
        return ((data.get("data") or {}).get("listDomains") or {}).get("total")

    def test_1_seed_is_idempotent(self):
        before = self._count_domains()
        proc = subprocess.run([sys.executable, SEED], capture_output=True, text=True, timeout=300)
        self.assertEqual(proc.returncode, 0, f"seed failed:\n{proc.stdout}\n{proc.stderr}")
        self.assertIn("Seed complete.", proc.stdout)
        self.assertEqual(self._count_domains(), before, "domain count changed after re-seed")

    def test_2_domains_present(self):
        for did in EXPECTED_DOMAINS:
            data = gql(self.op, "query($u:String!){ domain(urn:$u){ properties{ name } } }",
                       {"u": f"urn:li:domain:{did}"})
            self.assertIsNotNone(((data.get("data") or {}).get("domain") or {}).get("properties"),
                                 f"domain {did} missing")

    def test_3_data_products_present(self):
        for pid in EXPECTED_PRODUCTS:
            data = gql(self.op, "query($u:String!){ dataProduct(urn:$u){ properties{ name } } }",
                       {"u": f"urn:li:dataProduct:{pid}"})
            self.assertIsNotNone(((data.get("data") or {}).get("dataProduct") or {}).get("properties"),
                                 f"data product {pid} missing")

    def test_4_datasets_domain_scoped(self):
        for urn, want in ((MKT_DS, "Marketing"), (ANA_DS, "Analytics")):
            data = gql(self.op, "query($u:String!){ dataset(urn:$u){ domain{ domain{ properties{ name } } } } }",
                       {"u": urn})
            dom = (((data.get("data") or {}).get("dataset") or {}).get("domain") or {}).get("domain") or {}
            self.assertEqual((dom.get("properties") or {}).get("name"), want, f"{urn} not in {want}")

    def test_5_edit_only_policies_active(self):
        data = gql(self.op, "query{ listPolicies(input:{start:0,count:100}){ policies{ name state } } }")
        active = {p["name"] for p in data["data"]["listPolicies"]["policies"] if p["state"] == "ACTIVE"}
        self.assertTrue(EXPECTED_POLICIES <= active, f"missing/inactive: {EXPECTED_POLICIES - active}")


class BrokeringTests(unittest.TestCase):
    def test_marketing_group_claim(self):
        self.assertEqual(brokered_id_token_groups("datahub-marketing", "mkt-user", "password"), ["Marketing"])

    def test_analytics_group_claim(self):
        self.assertEqual(brokered_id_token_groups("datahub-analytics", "analytics-user", "password"), ["Analytics"])


class EnforcementTests(unittest.TestCase):
    def _check(self, idp, user, own_ds, other_ds):
        op = brokered_login_to_datahub(idp, user, "password")
        original = _get_editable_desc(op, own_ds).get("description")
        try:
            own_ok, own_msg = _try_edit(op, own_ds, f"integration-test {user}")
            other_ok, other_msg = _try_edit(op, other_ds, f"integration-test {user}")
            self.assertTrue(own_ok, f"{user} should edit own domain, got: {own_msg}")
            self.assertFalse(other_ok, f"{user} should NOT edit other domain, but edit succeeded")
            self.assertIn("nauthorized", other_msg, f"unexpected denial message: {other_msg}")
        finally:
            if own_ok:  # restore what we changed (denied edits never persisted)
                _try_edit(op, own_ds, original or "")

    def test_marketing_user(self):
        self._check("datahub-marketing", "mkt-user", MKT_DS, ANA_DS)

    def test_analytics_user(self):
        self._check("datahub-analytics", "analytics-user", ANA_DS, MKT_DS)


class PlatformAdminTokenTests(unittest.TestCase):
    """A platform admin (pa-user) logs in via direct SSO, mints a personal access token,
    and uses it for programmatic access. Verifies the PAT can create/delete domains
    (granted by the platform-admins policy) but is NOT a DataHub admin."""

    @classmethod
    def setUpClass(cls):
        op = sso_login_to_datahub(PA_USER, PA_PASS)
        cls.token = mint_pat(op, PA_URN, "integration-test-pat")
        # The platform-admins policy may have just been (re)created by the seed, and
        # DataHub refreshes its policy cache on an interval — wait until the granted
        # privilege is actually live before asserting on it.
        deadline = time.time() + 180
        while time.time() < deadline:
            if (_me_with_token(cls.token).get("platformPrivileges") or {}).get("manageDomains"):
                break
            time.sleep(5)

    def test_1_token_creates_and_deletes_domain(self):
        dom_id = f"it-tmp-{secrets.token_hex(4)}"
        res = gql_bearer(self.token, "mutation($i:CreateDomainInput!){ createDomain(input:$i) }",
                         {"i": {"id": dom_id, "name": dom_id,
                                "description": "temporary domain (integration test)"}})
        errs = res.get("errors") or []
        self.assertFalse(errs, f"createDomain via PAT failed: {errs}")
        urn = (res.get("data") or {}).get("createDomain")
        self.assertTrue(urn, "createDomain via PAT returned no urn")
        res2 = gql_bearer(self.token, "mutation($u:String!){ deleteDomain(urn:$u) }", {"u": urn})
        errs2 = res2.get("errors") or []
        self.assertFalse(errs2, f"deleteDomain via PAT failed: {errs2}")
        self.assertTrue((res2.get("data") or {}).get("deleteDomain"), "deleteDomain did not return true")

    def test_2_token_is_platform_admin_not_datahub_admin(self):
        me = _me_with_token(self.token)
        self.assertEqual((me.get("corpUser") or {}).get("urn"), PA_URN, "PAT did not resolve to pa-user")
        pp = me.get("platformPrivileges") or {}
        # Granted by the "Platform Admins - manage domains" policy.
        self.assertTrue(pp.get("manageDomains"), "pa-user should be able to manage domains")
        self.assertTrue(pp.get("createDomains"), "pa-user should be able to create domains")
        self.assertTrue(pp.get("generatePersonalAccessTokens"), "pa-user should be able to generate PATs")
        # NOT a DataHub admin: no policy/identity management.
        self.assertFalse(pp.get("managePolicies"), "pa-user must NOT manage policies (DataHub admin)")
        self.assertFalse(pp.get("manageIdentities"), "pa-user must NOT manage users/groups (DataHub admin)")
        # And an admin-only action (creating a policy) is actively denied.
        denied = gql_bearer(self.token, "mutation($i:PolicyUpdateInput!){ createPolicy(input:$i) }",
                            {"i": {"type": "PLATFORM", "name": f"it-should-fail-{secrets.token_hex(4)}",
                                   "state": "ACTIVE", "description": "should be denied",
                                   "privileges": ["MANAGE_POLICIES"],
                                   "actors": {"users": [], "groups": [], "resourceOwners": False,
                                              "allUsers": False, "allGroups": False}}})
        self.assertIsNone((denied.get("data") or {}).get("createPolicy"),
                          "pa-user must NOT be able to create policies")
        self.assertTrue(denied.get("errors"), "createPolicy by pa-user should be denied")


if __name__ == "__main__":
    unittest.main(verbosity=2)
