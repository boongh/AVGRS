"""Exercise the compiled private beta Observatory against local SQLite over HTTP."""

import json
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from secrets import token_bytes, token_urlsafe
from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import PROJECT_ROOT, import_module_from_path
from test_e2e_visuals_browser import _MarionetteClient
from test_local_trial import DIRECTION, _join, run_trial, serve_http

from avgrs.client import ApiClientError, AvgrsClient
from avgrs.service import ReputationConfig

WEB = PROJECT_ROOT / "web"
VITE = WEB / "node_modules/.bin/vite"
ELEMENT_ID = "element-6066-11e4-a52e-4f735466cecf"
SESSION_KEY = "avgrs.observatory.betaSession"
SIGN_IN = '[role="dialog"] form:has(input[type="password"])'
SIGN_IN_SUBMIT = f'{SIGN_IN} button[type="submit"]'
ROLE_BADGE = ".app-topbar .badge"
ADMIN_NAV = "nav button:has(.lucide-shield-check)"
INVITE_FORM = (
    "//form[.//label[normalize-space(.)='CONTRIBUTOR']/input[@type='checkbox']]"
)
USERNAME = '.join-panel input[autocomplete="username"]'


class Browser(_MarionetteClient):
    def evaluate(self, script, *args):
        result = self.command(
            "WebDriver:ExecuteScript", {"script": script, "args": args}
        )
        return result["value"]

    def wait_for(self, description, script, *args):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            value = self.evaluate(script, *args)
            if value:
                return value
            time.sleep(0.05)
        alert = self.evaluate(
            "return document.querySelector('[role=alert]')?.textContent;"
        )
        pytest.fail(f"Timed out waiting for {description}. Browser alert: {alert!r}")

    def navigate(self, url):
        self.command("WebDriver:Navigate", {"url": url})

    def find(self, selector, using="css selector"):
        result = self.command(
            "WebDriver:FindElement", {"using": using, "value": selector}
        )
        return result["value"][ELEMENT_ID]

    def has(self, selector):
        return self.evaluate(
            "return Boolean(document.querySelector(arguments[0]));", selector
        )

    def click(self, selector, using="css selector"):
        self.command("WebDriver:ElementClick", {"id": self.find(selector, using)})

    def type_into(self, selector, value, using="css selector"):
        self.command(
            "WebDriver:ElementSendKeys",
            {"id": self.find(selector, using), "text": value},
        )

    def wait_for_role(self, actor, role):
        self.wait_for(
            f"{actor} signed in as {role}",
            """
            const [actor, role, selector] = arguments;
            const account = document.querySelector('.sidebar-footer button');
            const badges = [...document.querySelectorAll(selector)];
            return account?.textContent.trim() === actor
                && badges.some(el => el.textContent === role)
                && !document.querySelector('[role=dialog]');
            """,
            actor,
            role,
            ROLE_BADGE,
        )

    def assert_session(self, token):
        assert self.evaluate(
            """
            const [key, token] = arguments;
            const session = JSON.parse(sessionStorage.getItem(key));
            const remaining = session?.expiresAt - Date.now();
            return session?.token === token
                && remaining > 0 && remaining <= 8 * 60 * 60 * 1000
                && !Object.values(localStorage).some(value => value.includes(token));
            """,
            SESSION_KEY,
            token,
        ), "Expected a short-lived browser credential in session storage only"

    def assert_signed_out(self):
        self.wait_for(
            "sign-in form with cleared credentials",
            """
            const input = document.querySelector(arguments[0]);
            return input?.value === '' && sessionStorage.getItem(arguments[1]) === null;
            """,
            f"{SIGN_IN} input[type=password]",
            SESSION_KEY,
        )
        assert not self.has(ADMIN_NAV)


@pytest.fixture
def beta_browser_bundle(tmp_path):
    for dependency in ("uvicorn", "fastapi", "jsonschema"):
        pytest.importorskip(dependency)
    if not os.access("/usr/bin/firefox", os.X_OK):
        pytest.skip("The Marionette harness requires /usr/bin/firefox")
    if not shutil.which("node") or not VITE.is_file():
        pytest.skip("Install Node and run npm --prefix web ci")

    output = tmp_path / "dist"
    subprocess.run(
        [str(VITE), "build", "--outDir", str(output)],
        cwd=WEB,
        env={**os.environ, "VITE_BETA": "true"},
        check=True,
        timeout=60,
    )
    return output


def issue_invitation(browser, url, label):
    browser.click("nav button:has(.lucide-key-round)")
    label_input = f"({INVITE_FORM}//input[not(@type) or @type='text'])[1]"
    browser.type_into(label_input, label, "xpath")
    # Make the selected role independent of the invitation form's defaults.
    for checkbox in browser.command(
        "WebDriver:FindElements",
        {"using": "xpath", "value": f"{INVITE_FORM}//input[@type='checkbox']"},
    ):
        element_id = checkbox[ELEMENT_ID]
        role = browser.evaluate(
            "return arguments[0].closest('label').textContent.trim();", checkbox
        )
        selected = browser.command("WebDriver:IsElementSelected", {"id": element_id})[
            "value"
        ]
        if selected != (role == "CONTRIBUTOR"):
            browser.command("WebDriver:ElementClick", {"id": element_id})
    browser.click(f"{INVITE_FORM}//button[@type='submit']", "xpath")
    return browser.wait_for(
        "new one-time invitation link",
        """
        return [...document.querySelectorAll('.credential-value pre')]
            .map(el => el.textContent.trim())
            .find(value => value.startsWith(arguments[0] + '/join'));
        """,
        url,
    )


def test_pending_reputation_settles_without_refresh(tmp_path, beta_browser_bundle):
    from avgrs.server import ServerConfig, create_app

    lab = import_module_from_path(
        "v02_invite_lab", PROJECT_ROOT / "scripts/v02_invite_lab.py"
    )
    bootstrap = token_urlsafe(32)
    config = ServerConfig(
        beta=True,
        use_sqlite_auth=True,
        db_path=str(tmp_path / "beta.db"),
        blob_root=str(tmp_path / "blobs"),
        bootstrap_admin_token=bootstrap,
        assignment_secret=token_bytes(32),
        reputation_config=ReputationConfig(settle_window_sec=3),
    )
    app = lab.wrap_spa(create_app(config=config), beta_browser_bundle)
    with serve_http(app) as url, Browser(tmp_path, "economy") as browser:
        (beta_browser_bundle / "beta-config.json").write_text(
            json.dumps({"agentBaseUrl": url}), encoding="utf-8"
        )
        owner = AvgrsClient(url, bearer_token=bootstrap)
        token = owner.mint_token("browser", expires_in_sec=3600)["token"]
        # Assigned reviewers must already be members at proposal time.
        runner = _join(owner, url, "runner", "EVIDENCER")
        reviewer = _join(owner, url, "reviewer", "REVIEWER")
        run_trial(url, url, token)
        browser.command("WebDriver:SetWindowRect", {"width": 1440, "height": 900})
        browser.navigate(url)
        browser.assert_signed_out()
        browser.type_into(f"{SIGN_IN} input[type=password]", token)
        browser.click(SIGN_IN_SUBMIT)
        browser.wait_for_role("owner", "SYSTEM_ADMIN")
        browser.click(ADMIN_NAV)
        row = """
            const rows = document.querySelectorAll('#econ-panel-reputation tbody tr');
            const bob = [...rows].find(r => r.cells[0].textContent.trim() === 'bob');
            if (!bob) return false;
            const [,rep,pending,next] = [...bob.cells].map(c => c.textContent.trim());
        """
        browser.wait_for(
            "audit awaiting a final decision",
            row
            + "return rep === '15.00' && pending === '+2.00' && next === 'Waiting';",
        )
        work = runner.claim_lease(
            worker_id="runner", direction_ids=[DIRECTION], work_kind="EVIDENCE_RUN"
        )
        assert work
        runner.submit_evidence(
            work.lease_id, claim_token=work.claim_token, evidence_payload={"sum": 4}
        )
        review = reviewer.claim_lease(
            worker_id="reviewer",
            direction_ids=[DIRECTION],
            work_kind="ACCEPTANCE_REVIEW",
        )
        assert review
        reviewer.submit_acceptance_review(
            review.lease_id,
            claim_token=review.claim_token,
            verdict="PASS",
            review_receipt={"sum": 4},
        )
        browser.wait_for(
            "scheduled credit",
            row + "return pending === '+2.00' && !!bob.cells[3].querySelector('time');",
        )
        browser.wait_for(
            "idle settlement without another event",
            row + "return rep === '17.00' && pending === '0.00' && next === '—';",
        )


def test_beta_observatory_browser(tmp_path, beta_browser_bundle):
    from avgrs.server import ServerConfig, create_app

    lab = import_module_from_path(
        "v02_invite_lab", PROJECT_ROOT / "scripts/v02_invite_lab.py"
    )
    database = tmp_path / "beta.db"
    bootstrap = token_urlsafe(32)
    config = ServerConfig(
        beta=True,
        use_sqlite_auth=True,
        db_path=str(database),
        blob_root=str(tmp_path / "blobs"),
        bootstrap_admin_token=bootstrap,
        assignment_secret=token_bytes(32),
    )
    app = lab.wrap_spa(create_app(config=config), beta_browser_bundle)

    with serve_http(app) as url:
        (beta_browser_bundle / "beta-config.json").write_text(
            json.dumps({"agentBaseUrl": url}), encoding="utf-8"
        )
        owner_pat = AvgrsClient(url, bearer_token=bootstrap).mint_token(
            "browser rehearsal", expires_in_sec=3600
        )
        owner_token = owner_pat["token"]
        owner_api = AvgrsClient(url, bearer_token=owner_token)
        [metadata] = [
            token
            for token in owner_api.list_tokens()["items"]
            if token["token_id"] == owner_pat["token_id"]
        ]
        assert metadata["expires_at"] - metadata["created_at"] == pytest.approx(3600)

        with (
            Browser(tmp_path, "owner") as owner,
            Browser(tmp_path, "participant") as participant,
        ):
            for browser in (owner, participant):
                browser.command(
                    "WebDriver:SetWindowRect", {"width": 1440, "height": 900}
                )
                browser.command("WebDriver:SetTimeouts", {"implicit": 5000})
                browser.navigate(url)
                browser.assert_signed_out()

            assert not owner.has('#avgrs-base-url, [role="dialog"] .preset-btn')
            owner.type_into(f"{SIGN_IN} input[type=password]", owner_token)
            owner.click(SIGN_IN_SUBMIT)
            owner.wait_for_role("owner", "SYSTEM_ADMIN")
            owner.assert_session(owner_token)
            assert owner.find(ADMIN_NAV)
            participant.assert_signed_out()

            invite_link = issue_invitation(owner, url, "Browser rehearsal")
            invite_url = urlsplit(invite_link)
            assert invite_url.path == "/join" and not invite_url.query
            assert parse_qs(invite_url.fragment).get("invite")
            [issued] = owner_api.admin_list_invites()["invites"]
            assert issued["status"] == "active"
            assert issued["roles"] == ["CONTRIBUTOR"]

            join_history_length = participant.evaluate("return history.length;") + 1
            participant.navigate(invite_link)
            assert participant.find(USERNAME)
            assert participant.evaluate("return location.href;") == f"{url}/join"
            assert participant.evaluate("return history.length;") == join_history_length
            [visited] = owner_api.admin_list_invites()["invites"]
            assert visited == issued, "Visiting the invite link must leave it unused"

            participant.type_into(USERNAME, "browser-participant")
            participant.click('.join-panel button[type="submit"]')
            joined_token = participant.wait_for(
                "one-time participant credential",
                "return document.querySelector(arguments[0])?.textContent;",
                ".join-panel .credential-value pre",
            )
            participant.click(".join-panel .credential-value ~ button[type=button]")
            participant.wait_for_role("browser-participant", "CONTRIBUTOR")
            participant.assert_session(joined_token)
            assert participant.evaluate("return location.href;") == f"{url}/"
            assert participant.evaluate("return history.length;") == join_history_length
            assert not participant.has(ADMIN_NAV)
            assert participant.find('main form button[type="submit"]')
            assert not participant.evaluate(
                """
                return Boolean(document.evaluate(
                    arguments[0], document, null, XPathResult.FIRST_ORDERED_NODE_TYPE
                ).singleNodeValue);
                """,
                INVITE_FORM,
            )
            [redeemed] = owner_api.admin_list_invites()["invites"]
            assert redeemed["invite_id"] == issued["invite_id"]
            assert redeemed["status"] == "used" and redeemed["used_by_actor_id"] == (
                "browser-participant"
            )

            participant.click(".sidebar-footer button")
            participant.click("//button[normalize-space(.)='Sign out']", "xpath")
            participant.assert_signed_out()
            participant.command("WebDriver:Refresh")
            participant.assert_signed_out()
            owner.assert_session(owner_token)

            # Expire the owner's real PAT without sleeping or enabling the test clock.
            with closing(sqlite3.connect(database)) as db, db:
                expired = db.execute(
                    "UPDATE api_tokens SET expires_at = 0 WHERE token_id = ?",
                    (owner_pat["token_id"],),
                )
                assert expired.rowcount == 1
            with pytest.raises(ApiClientError) as rejected:
                owner_api.get_me()
            assert rejected.value.status_code == 401
            owner.command("WebDriver:Refresh")
            owner.assert_signed_out()
            assert owner.has("[role=alert]")
