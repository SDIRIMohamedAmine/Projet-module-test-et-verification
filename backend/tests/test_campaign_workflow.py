"""Browser smoke test for the campaign workflow, using disposable local storage."""
from contextlib import contextmanager
import json
from pathlib import Path
import sys
from threading import Thread
from types import SimpleNamespace

from flask import send_from_directory
from playwright.sync_api import expect, sync_playwright
import pytest
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app import create_app
from app.config import Config
from app.models import ExplorationPage, db
from app.api import campaigns as campaign_api
from app.services import agent, github_source, scenario_generator
from app.services.executor import _covering_dialog, _read_near_label, _resolve_action_target
from app.services.explorer import EXTRACT_ELEMENTS_JS
from app.services.scenario_generator import _review_scenarios, _sanitize_scenarios
from demo_app.app import app as demo


@pytest.mark.parametrize("headers, message", [
    ({"Retry-After": "6"}, "try again in 50s"),
    ({}, "Please try again in 6s."),
])
def test_groq_retries_same_request_after_rate_limit(monkeypatch, headers, message):
    payload = {"model": "test-model", "messages": []}
    responses = iter([
        SimpleNamespace(status_code=429, headers=headers, text=message),
        SimpleNamespace(status_code=200),
    ])
    calls = []
    waits = []

    def post(url, **kwargs):
        calls.append((url, kwargs["json"]))
        return next(responses)

    monkeypatch.setattr(agent.requests, "post", post)
    monkeypatch.setattr(agent.time, "sleep", waits.append)
    url = "https://example.test/chat/completions"
    assert agent._post_with_rate_limit_retry(url, payload, {}).status_code == 200
    assert waits == [7]
    assert calls == [(url, payload), (url, payload)]


def test_groq_preserves_long_rate_limit_without_waiting(monkeypatch):
    response = SimpleNamespace(status_code=429, headers={}, text="Please try again in 2m.")
    monkeypatch.setattr(agent.requests, "post", lambda *args, **kwargs: response)
    monkeypatch.setattr(agent.time, "sleep", lambda _: pytest.fail("should not wait beyond the budget"))
    assert agent._post_with_rate_limit_retry("https://example.test", {}, {}) is response


def test_prompt_shrinks_when_provider_rejects_its_size(tmp_path, monkeypatch):
    text = ('{"error":{"message":"Request too large for model `qwen/qwen3.8-27b` in organization `org` service tier '
            '`on_demand` on input tokens per minute (ITPM): Limit 7000, Requested 7380, please reduce your message '
            'size and try again.","type":"tokens","code":"rate_limit_exceeded"}}')
    error = agent._error(SimpleNamespace(status_code=413, text=text))
    assert isinstance(error, agent.PromptTooLarge) and (error.limit, error.requested) == (7000, 7380)
    assert not isinstance(agent._error(SimpleNamespace(status_code=500, text="boom")), agent.PromptTooLarge)

    class TestConfig(Config):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{(tmp_path / 'budget.db').as_posix()}"
        GROQ_MODEL = "budget-test-model"

    sent = []

    def chat_json(system, user):
        sent.append(len(user.encode("utf-8")))
        if len(sent) == 1:
            raise error
        return {"ok": True}

    monkeypatch.setattr(agent, "chat_json", chat_json)
    monkeypatch.setattr(scenario_generator, "_learned_budgets", {})
    with create_app(TestConfig).app_context():
        build = lambda budget: "x" * budget
        assert scenario_generator.chat_within_budget("système", build) == {"ok": True}
        assert sent[0] == 20_000 and MIN_BYTES <= sent[1] <= 20_000 * 7000 // 7380 * 0.9
        scenario_generator.chat_within_budget("système", build)
        assert sent[2] == sent[1]  # le budget accepté est réutilisé pour ce modèle


MIN_BYTES = 3_000


def test_public_source_and_campaign_modes(tmp_path, monkeypatch):
    revision = "a" * 40
    tree = "b" * 40
    site = "http://127.0.0.1:5001"
    repo = "https://github.com/demo/website"
    api = "https://api.github.com/repos/demo/website"
    file = "client/src/pages/ProfilePage.jsx"
    raw = f"https://raw.githubusercontent.com/demo/website/{revision}/{file}"
    api_calls = []
    file_calls = []

    def get_json(url):
        api_calls.append(url)
        if url == api:
            return {"private": False, "default_branch": "main"}
        if url in (f"{api}/commits/main", f"{api}/commits/{revision}"):
            return {"sha": revision, "commit": {"tree": {"sha": tree}}}
        assert url == f"{api}/git/trees/{tree}?recursive=1"
        return {"tree": [
            {"path": file, "type": "blob", "size": 150},
            {"path": "client/.env", "type": "blob", "size": 80},
            {"path": "client/src/pages/Credentials.js", "type": "blob", "size": 80},
            {"path": "node_modules/pages/Profile.jsx", "type": "blob", "size": 80},
        ]}

    class SourceResponse:
        text = (
            '<button>Modifier</button>\nconst api_key = "do-not-forward"\n<input type="password" />\n'
            + '// supporting line that is deliberately long enough for multiple reads\n' * 200
        )

    def get_file(url):
        file_calls.append(url)
        assert url == raw
        return SourceResponse()

    monkeypatch.setattr(github_source, "_json", get_json)
    monkeypatch.setattr(github_source, "_get", get_file)
    monkeypatch.setattr(campaign_api, "run_in_background", lambda app, cid, job: job(cid))

    prompts = []

    def chat_json(system, user):
        parsed = json.loads(user)
        prompts.append(parsed)
        assert "do-not-forward" not in user
        if "ranges" in parsed:
            if not parsed["ranges"]:
                assert parsed["code_map"][file] == [
                    "L1 route (fichier) /ProfilePage", "L1 bouton «Modifier»", 'L3 champ <input type="password">']
                return {"reads": [{"path": file, "start": 1}]}
            chunk = parsed["ranges"][0]
            if chunk["start"] == 1:
                assert '<input type="password" />' in chunk["code"]
                assert "[masqué]" in chunk["code"]
                return {
                    "reads": [{"path": "client/.env", "start": 1}, {"path": file, "start": 120}],
                    "facts": [{"path": file, "line": 1, "fact": "Bouton Modifier visible"},
                              {"path": file, "line": 999, "fact": "FAIT INVENTÉ"}],
                }
            assert chunk["start"] == 120
            return {"facts": [{"path": file, "line": 120, "fact": "Deuxième plage consultée"}]}
        if "extraits" in parsed:
            assert parsed["extraits"][0]["path"] == file
            return {"proposals": [
                {"title": "Modifier le profil", "objective": "Ouvrir le profil", "expected_result": "Modifier visible"},
                {"title": "Ouvrir le catalogue", "objective": "Lister les produits", "expected_result": "Catalogue visible"},
            ]}
        assert parsed["repository_source"][0] == {
            "path": file, "kind": "fait", "excerpt": "L1 : Bouton Modifier visible"}
        assert {item["kind"] for item in parsed["repository_source"]} == {"fait", "carte", "code"}
        assert "FAIT INVENTÉ" not in user
        return {"scenarios": [{"title": "Vérifier le profil", "steps": [
            {"action": "goto", "value": site, "expect": {"type": "http_status", "value": "200"}},
        ]}]}

    monkeypatch.setattr(scenario_generator.agent, "chat_json", chat_json)

    class TestConfig(Config):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{(tmp_path / 'source.db').as_posix()}"
        GROQ_API_KEY = "mock-key"

    app = create_app(TestConfig)
    client = app.test_client()
    project = client.post("/api/projects", json={"name": "Test GitHub"}).json["id"]
    target = client.post(f"/api/projects/{project}/targets", json={"name": "Cible", "base_url": site}).json["id"]
    endpoint = f"/api/targets/{target}/campaigns"
    assert client.post(endpoint, json={"repository_url": "https://example.test/demo/website"}).status_code == 400
    assert client.post(endpoint, json={"generation_mode": "proposals"}).status_code == 400

    for mode in ("objective", "proposals"):
        response = client.post(endpoint, json={
            "repository_url": repo, "generation_mode": mode, "objective": "Vérifier le profil" if mode == "objective" else "",
        })
        assert response.status_code == 201
        path = f"/api/campaigns/{response.json['id']}"
        with app.app_context():
            from app.models import TestCampaign

            campaign = db.session.get(TestCampaign, response.json["id"])
            campaign.status = "explored"
            db.session.add(ExplorationPage(campaign_id=campaign.id, url=site, title="Accueil"))
            db.session.commit()
        selection = {}
        if mode == "proposals":
            assert client.post(path + "/propose-scenarios").status_code == 202
            assert len(client.get(path).json["configuration_snapshot"]["proposals"]) == 2
            assert client.post(path + "/generate-scenarios", json={"proposal_ids": [99]}).status_code == 400
            selection = {"proposal_ids": [1]}
        assert client.post(path + "/generate-scenarios", json=selection).status_code == 202
        assert len(client.get(path + "/scenarios").json) == 1
        source = client.get(path).json["configuration_snapshot"]["repository"]
        assert source["revision"] == revision
        assert [start for start, _ in source["line_ranges"][file]] == [1, 120]
        assert source["kind"] == "github" and source["map_entries"] == 3
    assert "Modifier le profil" in prompts[-1]["objective"]
    assert "Ouvrir le catalogue" not in prompts[-1]["objective"]
    assert f"{api}/commits/{revision}" in api_calls
    assert file_calls == [raw, raw, raw]


def test_local_source_is_bounded_and_mapped(tmp_path, monkeypatch):
    site = "http://127.0.0.1:5001"
    allowed = tmp_path / "sites"
    code = allowed / "shop"
    (code / "templates").mkdir(parents=True)
    (code / "node_modules" / "lib").mkdir(parents=True)
    (code / "app.py").write_text(
        '@app.route("/login", methods=["GET", "POST"])\ndef login():\n'
        '    flash("Identifiants invalides")\n    SECRET_KEY = "local-secret-value"\n',
        encoding="utf-8",
    )
    (code / "templates" / "login.html").write_text(
        '<form method="post" action="/login">\n  <input\n    id="username"\n    name="username" />\n'
        '  <button type="submit">Se connecter</button>\n</form>\n',
        encoding="utf-8",
    )
    (code / ".env").write_text("PASSWORD=never-read\n", encoding="utf-8")
    (code / "node_modules" / "lib" / "index.js").write_text('app.get("/vendored", f)\n', encoding="utf-8")
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    monkeypatch.setattr(campaign_api, "run_in_background", lambda app, cid, job: job(cid))
    prompts = []

    def chat_json(system, user):
        assert "local-secret-value" not in user and "never-read" not in user and "/vendored" not in user
        parsed = json.loads(user)
        prompts.append(parsed)
        if "ranges" in parsed:
            raise agent.AgentError("Erreur Groq (429) : limite atteinte")
        return {"scenarios": [{"title": "Connexion locale", "steps": [
            {"action": "goto", "value": site + "/login", "expect": {"type": "http_status", "value": "200"}},
        ]}]}

    monkeypatch.setattr(scenario_generator.agent, "chat_json", chat_json)

    class TestConfig(Config):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{(tmp_path / 'local.db').as_posix()}"
        GROQ_API_KEY = "mock-key"
        LOCAL_SOURCE_ROOTS = ""

    app = create_app(TestConfig)
    client = app.test_client()
    project = client.post("/api/projects", json={"name": "Test local"}).json["id"]
    target = client.post(f"/api/projects/{project}/targets", json={"name": "Cible", "base_url": site}).json["id"]
    endpoint = f"/api/targets/{target}/campaigns"
    body = {"source_path": str(code), "objective": "Tester la connexion"}

    disabled = client.post(endpoint, json=body)
    assert disabled.status_code == 400 and "LOCAL_SOURCE_ROOTS" in disabled.json["error"]
    app.config["LOCAL_SOURCE_ROOTS"] = str(allowed)
    for invalid in (str(outside), "shop", str(allowed / "missing")):
        assert client.post(endpoint, json={**body, "source_path": invalid}).status_code == 400
    both = {**body, "repository_url": "https://github.com/demo/website"}
    assert client.post(endpoint, json=both).status_code == 400

    created = client.post(endpoint, json=body)
    assert created.status_code == 201
    path = f"/api/campaigns/{created.json['id']}"
    with app.app_context():
        from app.models import TestCampaign

        campaign = db.session.get(TestCampaign, created.json["id"])
        campaign.status = "explored"
        db.session.add(ExplorationPage(campaign_id=campaign.id, url=site, title="Accueil"))
        db.session.commit()
    assert client.post(path + "/generate-scenarios").status_code == 202
    assert len(client.get(path + "/scenarios").json) == 1

    code_map = prompts[0]["code_map"]
    assert set(code_map) == {"app.py", "templates/login.html"}
    assert "L1 route GET/POST /login" in code_map["app.py"]
    assert "L3 message «Identifiants invalides»" in code_map["app.py"]
    assert 'L2 champ <input id="username" name="username">' in code_map["templates/login.html"]
    assert 'L5 bouton «Se connecter» type="submit"' in code_map["templates/login.html"]
    source = prompts[-1]["repository_source"]
    assert {item["kind"] for item in source} == {"carte"}
    snapshot = client.get(path).json["configuration_snapshot"]["repository"]
    assert snapshot["kind"] == "local" and snapshot["path"] == str(code.resolve())
    assert snapshot["map_files"] == ["app.py", "templates/login.html"] and snapshot["facts"] == 0


def test_generated_login_is_checked_against_exploration():
    base = "http://127.0.0.1:5001"
    login = base + "/login"
    scenarios = _sanitize_scenarios({"scenarios": [{"title": "Connexion", "steps": [
        {"action": "goto", "target": {"value": login}},
        {"action": "fill", "value": "{test_password}", "target": {"value": "#password"}},
        {"action": "click", "target": {"strategy": "role", "value": "button",
         "fallback": {"strategy": "text", "value": "Se connecter"}},
         "expect": {"type": "url_equals", "value": login}},
        {"action": "assert", "target": {"value": "body"},
         "expect": {"type": "visible", "value": "Indicateur utilisateur connecté"}},
    ]}]})
    observed = [{"url": login, "elements": [{"kind": "button", "text": "Se connecter"}]}]
    errors = _review_scenarios(scenarios, base, observed)
    assert any("sélecteur CSS" in error for error in errors)
    assert any("résultat de la connexion" in error for error in errors)
    steps = scenarios[0]["steps"]
    assert steps[0]["value"] == login
    assert steps[2]["target"]["value"] == "button=Se connecter"
    steps[2]["expect"] = {"type": "url_equals", "value": base + "/dashboard"}
    steps.pop()
    assert not _review_scenarios(scenarios, base, observed)


def test_live_page_observations_and_locators():
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.set_content("""
            <h1>Checkout</h1>
            <label for="email">Adresse e-mail</label><input id="email" type="email">
            <input id="nickname" type="text"><input id="password" type="password">
            <section><label>Quantité</label><div><button>−</button><span>1</span>
                <button onclick="this.previousElementSibling.textContent = '2'">+</button></div></section>
            <div><strong>Total</strong><span>9000.00 TND</span></div>
            <button id="checkout">Confirmer la réservation</button>
            <div role="dialog" style="display:none;position:fixed;inset:0;background:white">
                <h2>Connexion requise</h2><button>Connexion</button>
            </div>
        """)
        elements = page.evaluate(EXTRACT_ELEMENTS_JS)
        assert any(el["kind"] == "button" and el.get("text") == "+" and "1" in el.get("context", "") for el in elements)
        assert any(el["kind"] == "value" and el.get("context") == "Total9000.00 TND" for el in elements)

        field, fallback = _resolve_action_target(page, {"strategy": "placeholder", "value": "Adresse e-mail"}, "fill")
        assert fallback == "label"
        field.fill("qa@example.test")
        generic = {"strategy": "role", "value": "textbox"}
        email, _ = _resolve_action_target(page, generic, "fill", "{account_1_email}")
        password, _ = _resolve_action_target(page, generic, "fill", "{account_1_password}")
        assert email.get_attribute("id") == "email"
        assert password.get_attribute("id") == "password"
        with pytest.raises(ValueError, match="Plusieurs contrôles"):
            _resolve_action_target(page, generic, "fill", "Lina")
        page.evaluate("""() => {
            const button = document.createElement('button');
            button.textContent = 'Modifier';
            button.onclick = () => { button.textContent = 'Enregistrer'; };
            document.body.append(button);
        }""")
        edit, _ = _resolve_action_target(page, {"strategy": "css", "value": "button=Modifier"}, "click")
        edit.click()
        expect(page.locator('button:text-is("Enregistrer")')).to_be_visible()
        increment, fallback = _resolve_action_target(page, {
            "strategy": "css", "value": ".old-increment", "fallback": {"strategy": "role", "value": "button=+"},
        }, "click")
        assert fallback == "role"
        increment.click()
        assert _read_near_label(page, "Quantité") == "2"
        assert _read_near_label(page, "Total") == "9000.00 TND"
        with pytest.raises(ValueError, match="Plusieurs contrôles"):
            _resolve_action_target(page, {"strategy": "css", "value": "button"}, "click")
        page.get_by_role("button", name="Confirmer la réservation").evaluate(
            "button => button.addEventListener('click', () => document.querySelector('[role=dialog]').style.display = 'block')"
        )
        checkout = page.locator("#checkout")
        checkout.click()
        assert _covering_dialog(checkout) == "Connexion requise"
        browser.close()


def test_failed_scenario_is_repaired_from_live_error(tmp_path, monkeypatch):
    from app.api import execution as execution_api
    from app.models import TestCampaign, TestScenario, TestStep

    monkeypatch.setattr(execution_api, "run_in_background", lambda app, cid, job: job(cid))
    calls = []

    def chat_json(system, user):
        if "analyses des échecs" in system:
            return {"explanation": "Bouton absent", "hypothesis": "Libellé modifié", "confidence": "medium"}
        payload = json.loads(user)
        calls.append(payload)
        assert payload["failing_step"] == 4 and payload["result"]["status"] == "ERROR"
        assert "page_state" not in json.dumps(payload["result"])
        assert payload["failure_page"]["url"].endswith("/login")
        assert "Compte de test : demo / demo" in payload["failure_page"]["visible_text"]
        assert {"kind": "button", "text": "Se connecter"}.items() <= next(
            element for element in payload["failure_page"]["elements"] if element.get("kind") == "button"
        ).items()
        fixed = [dict(step, order=None) for step in payload["scenario"]["steps"]]
        if len(calls) == 2:
            assert payload["user_instruction"] == "Soumettre avec la touche Entrée"
            return {"diagnosis": "application", "explanation": "Le serveur refuse la connexion.", "steps": []}
        if len(calls) == 3:
            assert "identiques" in payload["review"]["problems"][0]
            fixed[3] = {"action": "press", "target": {"strategy": "css", "value": "#password"}, "value": "Enter",
                        "expect": {"type": "url_equals", "value": fixed[3]["expect"]["value"]}}
            return {"diagnosis": "application", "explanation": "Soumission par Entrée.",
                    "changes": ["Étape 4 : touche Entrée"], "steps": fixed}
        fixed[3]["target"] = {"strategy": "role", "value": "button=Se connecter"}
        return {"diagnosis": "test", "explanation": "Le bouton s’appelle « Se connecter ».",
                "changes": ["Étape 4 : nom du bouton corrigé"], "steps": fixed}

    monkeypatch.setattr(agent, "chat_json", chat_json)

    class TestConfig(Config):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{(tmp_path / 'repair.db').as_posix()}"
        EVIDENCE_DIR = str(tmp_path / "evidence")
        REPORTS_DIR = str(tmp_path / "reports")
        GROQ_API_KEY = "mock-key"

    with serve(demo) as site:
        app = create_app(TestConfig)
        client = app.test_client()
        project = client.post("/api/projects", json={"name": "Réparation"}).json["id"]
        target = client.post(f"/api/projects/{project}/targets", json={"name": "Démo", "base_url": site}).json["id"]
        campaign_id = client.post(f"/api/targets/{target}/campaigns", json={}).json["id"]
        steps = [
            ("goto", {"strategy": "css", "value": "body"}, site + "/login", None),
            ("fill", {"strategy": "label", "value": "Utilisateur"}, "demo", None),
            ("fill", {"strategy": "css", "value": "#password"}, "demo", None),
            ("click", {"strategy": "role", "value": "button=Envoyer"}, "",
             {"type": "url_equals", "value": site + "/dashboard"}),
        ]
        with app.app_context():
            campaign = db.session.get(TestCampaign, campaign_id)
            campaign.status = "scenarios_ready"
            scenario = TestScenario(campaign_id=campaign_id, title="Connexion démo", approval_status="approved",
                                    expected_result="Le tableau de bord s’affiche")
            db.session.add(scenario)
            db.session.flush()
            for order, (action, locator, value, expect) in enumerate(steps, 1):
                db.session.add(TestStep(scenario_id=scenario.id, step_order=order, action=action,
                                        parameters={"target": locator, "value": value, "expect": expect}))
            db.session.commit()
            scenario_id = scenario.id

        assert client.post(f"/api/scenarios/{scenario_id}/repair").status_code == 409  # pas encore exécuté
        assert client.post(f"/api/campaigns/{campaign_id}/execute").status_code == 202
        result = client.get(f"/api/campaigns/{campaign_id}/results").json["by_scenario"][str(scenario_id)]
        assert result["status"] == "ERROR"
        assert result["analysis"]["hypothesis"] == "Libellé modifié"

        proposal = client.post(f"/api/scenarios/{scenario_id}/repair").json
        assert proposal["diagnosis"] == "test" and not proposal["unchanged"]
        assert proposal["steps"][3]["target"] == {"strategy": "role", "value": "button=Se connecter"}
        assert proposal["original_steps"][3]["target"]["value"] == "button=Envoyer"
        assert proposal["changes"] == ["Étape 4 : nom du bouton corrigé"] and proposal["validation_errors"] == []
        assert client.get(f"/api/scenarios/{scenario_id}").json["steps"][3]["parameters"]["target"]["value"] == "button=Envoyer"

        insisted = client.post(f"/api/scenarios/{scenario_id}/repair",
                               json={"instruction": "Soumettre avec la touche Entrée"}).json
        assert len(calls) == 3
        assert insisted["diagnosis"] == "application" and not insisted["unchanged"]
        assert insisted["steps"][3]["action"] == "press" and insisted["validation_errors"] == []

        assert client.put(f"/api/scenarios/{scenario_id}", json={"steps": proposal["steps"]}).status_code == 200
        assert client.post(f"/api/campaigns/{campaign_id}/execute", json={"scenario_ids": [scenario_id]}).status_code == 409
        assert client.post(f"/api/scenarios/{scenario_id}/approval", json={"status": "approved"}).status_code == 200
        assert client.post(f"/api/campaigns/{campaign_id}/execute", json={"scenario_ids": "x"}).status_code == 400
        assert client.post(f"/api/campaigns/{campaign_id}/execute", json={"scenario_ids": [scenario_id]}).status_code == 202
        result = client.get(f"/api/campaigns/{campaign_id}/results").json["by_scenario"][str(scenario_id)]
        assert result["status"] == "PASSED", result["step_outcomes"]
        assert client.post(f"/api/scenarios/{scenario_id}/repair").status_code == 409


@contextmanager
def serve(app):
    server = make_server("127.0.0.1", 0, app, threaded=True)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        worker.join()
        server.server_close()


def test_campaign_from_browser(tmp_path):
    dist = ROOT / "frontend" / "dist"
    assert (dist / "index.html").is_file(), "Run npm run build in frontend first"

    class TestConfig(Config):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{(tmp_path / 'campaign.db').as_posix()}"
        GROQ_API_KEY = ""
        EVIDENCE_DIR = str(tmp_path / "evidence")
        REPORTS_DIR = str(tmp_path / "reports")

    app = create_app(TestConfig)

    @app.get("/")
    def index():
        return send_from_directory(dist, "index.html")

    @app.get("/assets/<path:name>")
    def assets(name):
        return send_from_directory(dist / "assets", name)

    with serve(demo) as target, serve(app) as platform, sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(platform)
        page.get_by_role("button", name="Créer un projet", exact=True).click()
        page.get_by_role("textbox", name="Nom", exact=True).fill("Validation locale")
        page.get_by_role("button", name="Enregistrer").click()
        page.get_by_role("button", name="Ajouter une cible", exact=True).click()
        page.get_by_role("textbox", name="Nom", exact=True).fill("Application de démonstration")
        page.get_by_role("textbox", name="URL de départ").fill(target + "/")
        page.get_by_role("spinbutton", name="Pages", exact=True).fill("2")
        page.get_by_role("button", name="Enregistrer").click()
        page.get_by_role("textbox", name="Objectif facultatif").fill("Vérifier la navigation")
        page.get_by_role("button", name="Créer la campagne").click()
        page.get_by_role("button", name="Explorer la cible").click()
        generate = page.get_by_role("button", name="Générer les scénarios")
        expect(generate).to_be_enabled(timeout=30_000)
        generate.click()
        approve = page.get_by_role("button", name="Approuver les scénarios en attente")
        expect(approve).to_be_enabled(timeout=30_000)
        approve.click()
        scenario = page.locator("article").first
        scenario.get_by_role("button", name="Modifier").click()
        scenario.get_by_role("textbox", name="Titre", exact=True).fill("Scénario relu")
        scenario.get_by_role("button", name="Enregistrer").click()
        expect(scenario.get_by_text("Modifié", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="Exécuter les scénarios approuvés (1)")).to_be_visible()
        scenario.get_by_role("button", name="Approuver", exact=True).click()
        page.get_by_role("button", name="Exécuter les scénarios approuvés (2)").click()
        report = page.get_by_role("link", name="Consulter le rapport")
        expect(report).to_be_visible(timeout=45_000)
        expect(page.get_by_text("PASSED 2", exact=True)).to_be_visible()
        result = page.request.get(platform + report.get_attribute("href"))
        assert result.ok and "Scénario relu" in result.text()
        assert "Titre conforme" in result.text()
        evidence = page.get_by_role("link", name="screenshot", exact=False).first
        assert page.request.get(platform + evidence.get_attribute("href")).ok
        page.get_by_role("button", name="Nouvelle campagne", exact=True).click()
        page.get_by_role("button", name="Campagne #1", exact=False).click()
        page.get_by_role("button", name="Résultats", exact=True).click()
        expect(report).to_be_visible()

        page.get_by_role("button", name="Modifier", exact=True).click()
        page.get_by_text("Identifiants de test", exact=True).click()
        for index, name in enumerate(("test_user", "test_password")):
            page.get_by_role("button", name="Ajouter une variable").click()
            page.locator(f'[name="credential-name-{index}"]').fill(name)
            page.locator(f'[name="credential-value-{index}"]').fill("demo")
        page.get_by_role("button", name="Enregistrer").click()
        page.get_by_role("button", name="Nouvelle campagne", exact=True).click()
        expect(page.get_by_text("{test_password}", exact=True)).to_be_visible()
        configuration = page.request.get(platform + "/api/projects/1").json()["targets"][0]
        assert configuration["credential_names"] == ["test_password", "test_user"]
        assert "credentials" not in configuration["configuration"]

        page.get_by_role("button", name="Créer la campagne").click()
        page.get_by_role("button", name="Explorer la cible").click()
        expect(generate).to_be_enabled(timeout=30_000)
        generate.click()
        expect(approve).to_be_enabled(timeout=30_000)
        scenario.get_by_role("button", name="Modifier").click()
        steps = [
            {"action": "goto", "target": {"value": target + "/login"}},
            {"action": "fill", "target": {"value": "#username"}, "value": "{test_user}"},
            {"action": "fill", "target": {"value": "#password"}, "value": "{test_password}",
             "expect": {"type": "value_equals", "value": "{test_password}"}},
            {"action": "click", "target": {"value": "button[type=submit]"},
             "expect": {"type": "url_equals", "value": target + "/dashboard"}},
            {"action": "read_text", "target": {"value": ".ok"}},
            {"action": "goto", "value": target + "/missing-test-page",
             "expect": {"type": "http_status", "value": "200"}},
            {"action": "goto", "value": target + "/logout"},
        ]
        scenario.get_by_role("textbox", name="Étapes (JSON)").fill(json.dumps(steps))
        scenario.get_by_role("button", name="Enregistrer").click()
        scenario.get_by_role("button", name="Approuver", exact=True).click()
        page.get_by_role("button", name="Exécuter les scénarios approuvés (1)").click()
        expect(report).to_be_visible(timeout=45_000)
        report_body = page.request.get(platform + report.get_attribute("href")).text()
        assert "Texte relevé : Connexion réussie." in report_body
        assert "Valeur de test conforme" in report_body
        result = page.request.get(platform + "/api/campaigns/2/results").json()["by_scenario"]
        outcome = next(iter(result.values()))
        assert [step["status"] for step in outcome["step_outcomes"]][-2:] == ["FAILED", "SKIPPED"]
        log_id = next(evidence["id"] for evidence in outcome["evidences"] if evidence["type"] == "log")
        assert f"HTTP 404 — GET {target}/missing-test-page" in page.request.get(
            platform + f"/api/evidences/{log_id}/file"
        ).text()
        assert "screenshot #" not in report_body
        assert "trace #" not in report_body
        assert "video #" not in report_body
        scenario_id = next(iter(result))
        steps[3]["expect"]["value"] = target + "/login"
        invalid = page.request.put(platform + f"/api/scenarios/{scenario_id}", data={"steps": steps})
        assert invalid.ok and invalid.json()["validation_errors"]
        approval = page.request.post(platform + f"/api/scenarios/{scenario_id}/approval",
                                     data={"status": "approved"})
        assert approval.status == 409
        browser.close()
