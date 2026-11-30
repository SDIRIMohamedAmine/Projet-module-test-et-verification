"""Exécution des scénarios approuvés avec Playwright (FR-25..FR-37)."""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import urljoin

from ..models import Evidence, TestCampaign, TestResult, TestScenario, db
from .security import build_allowed_hosts, find_forbidden_action, is_url_allowed, mask_secrets
from .verifier import StepOutcome, combine_outcomes

STEP_TIMEOUT_MS = 10000


def _visible_form_fields(page) -> str:
    fields = page.locator("input:visible, textarea:visible").evaluate_all(
        """fields => fields.slice(0, 8).map(field => {
            const label = field.getAttribute('aria-label') ||
                Array.from(field.labels || [], item => item.textContent.trim()).join(' ');
            const placeholder = field.getAttribute('placeholder');
            return [
                'type=' + field.type,
                label && 'label=' + JSON.stringify(label.slice(0, 70)),
                placeholder && 'placeholder=' + JSON.stringify(placeholder.slice(0, 70)),
                field.id && 'id=' + JSON.stringify(field.id.slice(0, 70)),
            ].filter(Boolean).join(', ');
        })"""
    )
    return " | ".join(fields) or "aucun champ visible"


def _navigation_url(value: str, target: dict, base_url: str) -> str:
    destination = value.strip()
    if not destination:
        candidate = str(target.get("value") or "").strip()
        if candidate.startswith(("http://", "https://", "/")):
            destination = candidate
    if not destination:
        raise ValueError("URL de navigation manquante : renseignez value pour l’action goto")
    return urljoin(base_url, destination)


def _locator_for(page, target: dict, *, exact=False):
    strategy = (target or {}).get("strategy", "css")
    value = (target or {}).get("value", "")
    if not value:
        raise ValueError("Cible de l'étape vide")
    if strategy == "css" and re.fullmatch(
        r"(button|link|textbox|checkbox|combobox|radio|heading|dialog|tab|menuitem|option)=.+", value
    ):
        strategy = "role"
        exact = True
    if strategy == "role":
        # value: "role=nom" ou "role"
        if "=" in value:
            role, name = value.split("=", 1)
            return page.get_by_role(role.strip(), name=name.strip() or None, exact=exact)
        return page.get_by_role(value.strip())
    if strategy == "label":
        return page.get_by_label(value, exact=exact)
    if strategy == "placeholder":
        return page.get_by_placeholder(value, exact=exact)
    if strategy == "text":
        return page.get_by_text(value, exact=exact)
    if strategy == "testid":
        return page.get_by_test_id(value)
    return page.locator(value)


def _resolve_action_target(page, target, action, value=""):
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    fallback = target.get("fallback")
    inferred_field_type = None
    if action == "fill" and (target.get("strategy"), target.get("value")) in {
        ("role", "textbox"), ("css", "textbox"), ("css", "input"),
    } and re.fullmatch(r"\{[A-Za-z_][A-Za-z0-9_]*\}", value):
        words = set(value[1:-1].lower().split("_"))
        field_type = (
            "password" if words & {"password", "passwd", "pwd"}
            else "email" if words & {"email", "mail"} else None
        )
        if field_type:
            inferred_field_type = field_type
            target = {"strategy": "css", "value": f"input[type='{field_type}']"}
            fallback = None

    if not fallback and action == "fill":
        equivalent = {"placeholder": "label", "label": "placeholder"}.get(target.get("strategy"))
        if equivalent:
            fallback = {"strategy": equivalent, "value": target["value"]}
    visible = page.locator(":visible")
    locator = _locator_for(page, target).and_(visible)
    try:
        locator.first.wait_for(state="visible", timeout=1500 if fallback else STEP_TIMEOUT_MS)
    except PlaywrightTimeoutError:
        if not fallback:
            raise
        locator = _locator_for(page, fallback, exact=True).and_(visible)
        locator.first.wait_for(state="visible", timeout=STEP_TIMEOUT_MS)
        strategy = fallback["strategy"]
    else:
        strategy = f"type={inferred_field_type}" if inferred_field_type else None
    if locator.count() != 1:
        raise ValueError("Plusieurs contrôles visibles correspondent à la cible ; précisez le sélecteur")
    return locator, strategy


def _covering_dialog(locator):
    return locator.evaluate(
        """target => {
            const rect = target.getBoundingClientRect();
            let hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
            if (!hit || target.contains(hit) || hit.contains(target)) return '';
            const dialog = hit.closest('dialog, [role=dialog], [aria-modal=true]');
            for (let node = dialog || hit; node; node = node.parentElement) {
                const bounds = node.getBoundingClientRect();
                const fullscreen = getComputedStyle(node).position === 'fixed' &&
                    bounds.width >= innerWidth * .9 && bounds.height >= innerHeight * .9;
                if (node === dialog || fullscreen) {
                    const heading = node.querySelector('h1,h2,h3,[role=heading]');
                    return (heading?.innerText || node.getAttribute('aria-label') || 'dialogue sans titre')
                        .trim().slice(0, 100);
                }
            }
            return '';
        }""",
        timeout=1000,
    )


def _read_near_label(page, label):
    anchor = page.get_by_text(label, exact=True).and_(page.locator(":visible"))
    return anchor.evaluate(
        r"""label => {
            for (const group of [label.parentElement, label.parentElement?.parentElement]) {
                if (!group || group.matches('body, main, form')) break;
                const values = [...group.querySelectorAll('span, output, dd, strong, b, p, [data-testid]')]
                    .filter(el => el !== label && !el.contains(label) && !label.contains(el)
                        && !el.childElementCount && el.getClientRects().length
                        && getComputedStyle(el).visibility === 'visible')
                    .map(el => el.innerText.trim())
                    .filter(text => /^\s*[+−-]?\d[\d., \u00a0\u202f]*(?:\s*(?:[A-Z]{3}|[€$£]))?\s*$/.test(text));
                if (values.length === 1) return values[0];
                if (values.length > 1) break;
            }
            throw new Error('Aucun montant ou nombre unique à proximité du libellé');
        }""",
        timeout=STEP_TIMEOUT_MS,
    )


def _check_expect(
    page,
    expect: dict,
    last_status: int | None,
    console_errors: list,
    target: dict | None = None,
    resolved_locator=None,
) -> tuple[bool, str]:
    etype = expect.get("type")
    value = str(expect.get("value", ""))
    if etype == "visible":
        if value:
            loc = _locator_for(page, {"strategy": "css", "value": value})
            sel = value
        else:
            loc = resolved_locator or _locator_for(page, target or {"strategy": "css", "value": "body"})
            sel = (target or {}).get("value") or "body"
        loc.first.wait_for(state="visible", timeout=STEP_TIMEOUT_MS)
        return True, f"Élément visible : {sel}"
    if etype == "hidden":
        sel = value or (target or {}).get("value") or ""
        loc = _locator_for(page, {"strategy": "css", "value": sel})
        loc.first.wait_for(state="hidden", timeout=STEP_TIMEOUT_MS)
        return True, f"Élément masqué : {sel}"
    if etype == "text_contains":
        content = page.content()
        if value and value in content:
            return True, f"Texte présent : {value!r}"
        return False, f"Texte absent de la page : {value!r}"
    if etype == "title_equals":
        actual = page.title()
        if actual == value:
            return True, f"Titre conforme : {actual!r}"
        return False, f"Titre inattendu : {actual!r} (attendu : {value!r})"
    if etype == "url_equals":
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        if not value.strip():
            return False, "URL attendue manquante"
        expected = urljoin(page.url, value.strip())
        try:
            page.wait_for_url(lambda current: current == expected, timeout=STEP_TIMEOUT_MS)
        except PlaywrightTimeoutError:
            return False, f"URL inattendue : {page.url} (attendu : {expected})"
        return True, f"URL conforme : {page.url}"
    if etype == "url_matches":
        current = page.url
        pattern = value if any(c in value for c in ".*+?[]()") else re.escape(value)
        if re.search(pattern, current, re.I):
            return True, f"URL conforme : {current}"
        return False, f"URL inattendue : {current} (attendu : {value})"
    if etype == "http_status":
        try:
            expected = int(value)
        except ValueError:
            return False, f"Valeur http_status invalide : {value!r}"
        if last_status is None:
            return False, "Aucune réponse HTTP observée pour cette vérification"
        if last_status == expected:
            return True, f"Statut HTTP {last_status}"
        return False, f"Statut HTTP {last_status} (attendu {expected})"
    if etype == "no_console_error":
        if console_errors:
            return False, f"{len(console_errors)} erreur(s) JS : {console_errors[0][:200]}"
        return True, "Aucune erreur JavaScript"
    if etype == "value_equals":
        loc = resolved_locator or _locator_for(page, target or {"strategy": "css", "value": value})
        actual = loc.input_value(timeout=STEP_TIMEOUT_MS)
        if actual == value:
            return True, f"Valeur conforme : {value!r}"
        return False, f"Valeur inattendue : {actual!r} (attendu : {value!r})"
    return False, f"Type de vérification inconnu : {etype}"


FAILURE_STATE_ELEMENTS = 80
# Messages visibles (erreurs, alertes, validation) et texte de la page lors d'un échec.
PAGE_MESSAGES_JS = r"""() => {
    const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
    const clean = text => (text || '').trim().replace(/\s+/g, ' ');
    const messages = [];
    document.querySelectorAll(
        '[role=alert], [role=status], [aria-live], .error, .errors, .alert, .invalid-feedback, ' +
        '.text-danger, .toast, .notification, .flash, .message, .warning, .warn, [class*=error], [class*=Error]'
    ).forEach(el => {
        const text = clean(el.innerText).slice(0, 200);
        if (text && visible(el) && !messages.includes(text)) messages.push(text);
    });
    const invalid = [...document.querySelectorAll('input, textarea, select')]
        .filter(el => visible(el) && (el.matches(':invalid') || el.getAttribute('aria-invalid') === 'true'))
        .map(el => clean(el.getAttribute('name') || el.id || el.getAttribute('placeholder') || el.type)
            + (el.validationMessage ? ' : ' + el.validationMessage : ''));
    return {
        messages: messages.slice(0, 10),
        invalid_fields: invalid.slice(0, 10),
        visible_text: clean(document.body && document.body.innerText).slice(0, 1500),
    };
}"""


def _failure_page_state(page, secrets: list[str]) -> dict | None:
    """Relève l'état réel de la page lors d'un échec, pour l'analyse et la correction par l'IA."""
    from .explorer import EXTRACT_ELEMENTS_JS

    try:
        elements = page.evaluate(EXTRACT_ELEMENTS_JS)[:FAILURE_STATE_ELEMENTS]
        state = {"url": page.url, "title": page.title(), "elements": elements, **page.evaluate(PAGE_MESSAGES_JS)}
    except Exception:  # noqa: BLE001 — page fermée ou indisponible
        return None

    def masked(value):
        if isinstance(value, str):
            return mask_secrets(value, secrets)
        if isinstance(value, list):
            return [masked(item) for item in value]
        if isinstance(value, dict):
            return {key: masked(item) for key, item in value.items()}
        return value

    return masked(state)


def _perform_action(page, action: str, locator, value: str) -> int | None:
    """Réalise l'action, retourne le statut HTTP de la dernière navigation si pertinent."""
    timeout = STEP_TIMEOUT_MS
    if action == "goto":
        resp = page.goto(value, wait_until="domcontentloaded", timeout=timeout)
        try:
            page.wait_for_load_state("networkidle", timeout=5000)
        except Exception:  # noqa: BLE001
            pass
        return resp.status if resp else None
    if action == "click":
        locator.click(timeout=timeout)
        return None
    if action == "fill":
        locator.fill(value, timeout=timeout)
        return None
    if action == "select":
        locator.select_option(value, timeout=timeout)
        return None
    if action == "check":
        locator.check(timeout=timeout)
        return None
    if action == "uncheck":
        locator.uncheck(timeout=timeout)
        return None
    if action == "press":
        page.keyboard.press(value or "Enter")
        return None
    if action == "wait":
        page.wait_for_timeout(min(int(float(value or 500)), 10000))
        return None
    if action == "assert":
        return None
    raise ValueError(f"Action inconnue : {action}")


def execute_campaign(campaign_id: int, scenario_ids=None) -> None:
    """Exécute les scénarios approuvés, ou seulement ceux de scenario_ids s'il est fourni."""
    from flask import current_app
    from playwright.sync_api import sync_playwright

    campaign = db.session.get(TestCampaign, campaign_id)
    if not campaign:
        return

    query = TestScenario.query.filter_by(campaign_id=campaign_id, approval_status="approved")
    if scenario_ids:
        query = query.filter(TestScenario.id.in_(scenario_ids))
    scenarios = query.order_by(TestScenario.id).all()
    # nettoie les anciens résultats
    for sc in scenarios:
        if sc.result:
            db.session.delete(sc.result)
    db.session.commit()

    campaign.status = "executing"
    campaign.task_stage = "execution"
    campaign.task_progress = 0
    campaign.task_message = f"Exécution de {len(scenarios)} scénario(s)…"
    campaign.error_message = None
    if not campaign.started_at:
        from ..models import utcnow

        campaign.started_at = utcnow()
    db.session.commit()

    config = dict(campaign.target.configuration or {})
    secrets = [str(v) for v in (config.get("credentials") or {}).values() if v]
    forbidden_patterns = config.get("forbidden_action_patterns") or []
    allow_destructive = bool(config.get("allow_destructive_actions", False))
    limits = dict(current_app.config["DEFAULT_EXPLORATION_LIMITS"])
    limits.update(config.get("limits") or {})

    evidence_root = Path(current_app.config["EVIDENCE_DIR"]) / str(campaign_id)
    evidence_root.mkdir(parents=True, exist_ok=True)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            for idx, scenario in enumerate(scenarios):
                campaign.task_progress = int(idx / max(1, len(scenarios)) * 100)
                campaign.task_message = f"Exécution : {scenario.title}"
                db.session.commit()
                _execute_scenario(
                    browser,
                    campaign,
                    scenario,
                    config,
                    secrets,
                    forbidden_patterns,
                    allow_destructive,
                    evidence_root,
                    p,
                )
            browser.close()
    except Exception as exc:  # noqa: BLE001
        campaign.status = "failed"
        campaign.task_stage = "failed"
        campaign.error_message = f"Échec de l'exécution : {exc}"[:2000]
        campaign.task_message = campaign.error_message
        db.session.commit()
        return

    from ..models import utcnow

    campaign.status = "completed"
    campaign.task_stage = "execution_done"
    campaign.task_progress = 100
    campaign.finished_at = utcnow()
    counts = {}
    for sc in scenarios:
        if sc.result:
            counts[sc.result.status] = counts.get(sc.result.status, 0) + 1
    campaign.task_message = "Exécution terminée : " + ", ".join(
        f"{v} {k}" for k, v in sorted(counts.items())
    )
    db.session.commit()

    _run_analysis(campaign_id, [sc.id for sc in scenarios])


def _execute_scenario(
    browser,
    campaign: TestCampaign,
    scenario: TestScenario,
    config: dict,
    secrets: list[str],
    forbidden_patterns: list[str],
    allow_destructive: bool,
    evidence_root: Path,
    p,
) -> None:
    from ..models import utcnow

    result = TestResult(
        scenario_id=scenario.id,
        status="SKIPPED",
        started_at=utcnow(),
        step_outcomes=[],
    )
    db.session.add(result)
    db.session.flush()

    scenario_dir = evidence_root / f"scenario_{scenario.id}"
    scenario_dir.mkdir(parents=True, exist_ok=True)

    recording_options = {} if secrets else {
        "record_video_dir": str(scenario_dir / "videos"),
        "record_video_size": {"width": 1280, "height": 720},
    }
    context = browser.new_context(
        ignore_https_errors=True,
        viewport={"width": 1280, "height": 720},
        **recording_options,
    )
    if not secrets:
        context.tracing.start(screenshots=True, snapshots=True, sources=False)
    page = context.new_page()

    console_errors: list[str] = []
    failed_requests: list[str] = []
    http_errors: list[str] = []
    last_status: int | None = None

    def on_console(msg):
        if msg.type == "error":
            console_errors.append(mask_secrets(msg.text[:500], secrets))

    def on_page_error(exc):
        console_errors.append(mask_secrets(f"PageError: {exc}", secrets))

    def on_request_failed(req):
        failed_requests.append(mask_secrets(f"{req.url[:300]} — {req.failure}", secrets))

    def on_response(response):
        if response.status >= 400 and response.request.resource_type in ("document", "xhr", "fetch"):
            url = response.url.split("?", 1)[0].split("#", 1)[0]
            entry = mask_secrets(f"HTTP {response.status} — {response.request.method} {url}", secrets)
            if entry not in http_errors:
                http_errors.append(entry)

    page.on("console", on_console)
    page.on("pageerror", on_page_error)
    page.on("requestfailed", on_request_failed)
    page.on("response", on_response)

    outcomes: list[StepOutcome] = []
    has_verified_expect = False
    blocked = False
    credentials = config.get("credentials") or {}
    base_url = campaign.target.base_url
    allowed_hosts = build_allowed_hosts(base_url, config.get("extra_domains"))

    steps = sorted(scenario.steps, key=lambda s: s.step_order)
    for step in steps:
        params = step.parameters or {}
        target = params.get("target") or {}
        value = str(params.get("value") or "")
        expect = params.get("expect")
        order = step.step_order

        if blocked:
            outcomes.append(
                StepOutcome(order, step.action, "SKIPPED", "Étape non exécutée après l’interruption du scénario")
            )
            continue

        # actions interdites (§10.6-7)
        if not allow_destructive:
            forbidden = find_forbidden_action(step.action, params, forbidden_patterns)
            if forbidden:
                outcomes.append(
                    StepOutcome(
                        order,
                        step.action,
                        "BLOCKED",
                        f"Action interdite par la politique de sécurité (motif : {forbidden})",
                    )
                )
                blocked = True
                continue

        # injection de credentials si la valeur correspond à un identifiant configuré
        fill_value = value
        if step.action == "fill" and re.fullmatch(r"\{[A-Za-z_][A-Za-z0-9_]*\}", value):
            fill_value = credentials.get(value[1:-1])
            if not fill_value:
                outcomes.append(StepOutcome(order, step.action, "BLOCKED", "Variable de test introuvable"))
                blocked = True
                continue
            if not is_url_allowed(page.url, allowed_hosts, base_url):
                outcomes.append(StepOutcome(order, step.action, "BLOCKED", "Domaine non autorisé pour les identifiants"))
                blocked = True
                continue

        outcome_status = "PASSED"
        message = ""
        try:
            locator = None
            fallback_strategy = None
            if step.action in {"click", "fill", "select", "check", "uncheck", "read_text"} and target.get("strategy") != "near":
                locator, fallback_strategy = _resolve_action_target(page, target, step.action, value)
            if step.action == "goto":
                fill_value = _navigation_url(value, target, base_url)
                if not is_url_allowed(fill_value, allowed_hosts, base_url):
                    raise ValueError("URL de navigation hors du périmètre autorisé")
            if step.action == "read_text":
                if target.get("strategy") == "near":
                    observed_text = _read_near_label(page, target["value"])
                else:
                    observed_text = locator.inner_text(timeout=STEP_TIMEOUT_MS).strip()
                message = f"Texte relevé : {observed_text[:500]}"
            else:
                nav_status = _perform_action(page, step.action, locator, fill_value)
                if nav_status is not None:
                    last_status = nav_status
            if expect:
                has_verified_expect = True
                if (
                    step.action == "fill" and value != fill_value
                    and expect.get("type") == "value_equals"
                    and expect.get("value") == value
                ):
                    actual = locator.input_value(timeout=STEP_TIMEOUT_MS)
                    ok = actual == fill_value
                    detail = "Valeur de test conforme" if ok else "Valeur de test inattendue"
                else:
                    ok, detail = _check_expect(page, expect, last_status, console_errors, target, locator)
                outcome_status = "PASSED" if ok else "FAILED"
                if not ok:
                    blocked = True
                message = f"{message} · {detail}" if message else detail
            elif not message:
                message = f"Étape '{step.action}' exécutée"
            if fallback_strategy:
                message += f" · Localisateur de repli trouvé sur la page ({fallback_strategy})"
        except Exception as exc:  # noqa: BLE001 — élément absent / timeout
            outcome_status = "ERROR"
            message = str(exc)
            blocked = True
            if step.action == "fill":
                try:
                    message = f"{message[:350]}\nChamps observés : {_visible_form_fields(page)}"
                except Exception:  # noqa: BLE001 — page indisponible
                    pass
            if step.action == "click" and locator is not None:
                try:
                    dialog = _covering_dialog(locator)
                    if dialog:
                        message = f"Clic bloqué par un dialogue visible : {dialog}\n{message}"
                except Exception:  # noqa: BLE001 — page ou cible indisponible
                    pass

        page_state = _failure_page_state(page, secrets) if outcome_status in ("FAILED", "ERROR") else None

        # capture par étape
        screenshot_rel = None
        if not secrets:
            try:
                shot_path = scenario_dir / f"step_{order:02d}.png"
                page.screenshot(path=str(shot_path), full_page=False)
                screenshot_rel = str(shot_path)
                db.session.add(Evidence(
                    test_result_id=result.id,
                    evidence_type="screenshot",
                    file_path=str(shot_path),
                    evidence_metadata={"step_order": order, "status": outcome_status},
                ))
            except Exception:  # noqa: BLE001
                pass

        outcomes.append(
            StepOutcome(
                order,
                step.action,
                outcome_status,
                mask_secrets(message, secrets)[:650],
                expect.get("type") if expect else None,
                screenshot_rel,
                page_state,
            )
        )
        db.session.commit()

    # erreurs JS / réseau → WARNING si PASSED (FR-33)
    runtime_warnings = []
    if console_errors:
        runtime_warnings.append(f"{len(console_errors)} erreur(s) JS")
    if failed_requests:
        runtime_warnings.append(f"{len(failed_requests)} requête(s) échouée(s)")
    if http_errors:
        runtime_warnings.append(f"{len(http_errors)} erreur(s) HTTP distincte(s)")

    verdict = combine_outcomes(outcomes, has_verified_expect, runtime_warnings)

    # journaux + trace en preuves
    log_path = scenario_dir / "log.txt"
    log_lines = [
        f"Statut final : {verdict.status}",
        f"Résumé : {verdict.summary}",
        "",
        "== Erreurs JS ==",
        *console_errors,
        "",
        "== Requêtes échouées ==",
        *failed_requests,
        "",
        "== Réponses HTTP en erreur ==",
        *http_errors,
        "",
        "== Étapes ==",
        *[f"{o.step_order}. [{o.status}] {o.action} — {o.message}" for o in outcomes],
    ]
    log_path.write_text("\n".join(log_lines), encoding="utf-8")
    db.session.add(
        Evidence(
            test_result_id=result.id,
            evidence_type="log",
            file_path=str(log_path),
            evidence_metadata={"console_errors": len(console_errors)},
        )
    )

    if not secrets:
        _save_recordings(context, scenario_dir, result)

    try:
        context.close()
    except Exception:  # noqa: BLE001
        pass

    result.status = verdict.status
    result.actual_result = verdict.summary
    result.error_summary = (
        verdict.summary if verdict.status in ("FAILED", "ERROR", "BLOCKED") else None
    )
    result.step_outcomes = [o.to_dict() for o in verdict.outcomes]
    result.finished_at = utcnow()
    db.session.commit()


def _save_recordings(context, scenario_dir, result):
    try:
        trace_path = scenario_dir / "trace.zip"
        context.tracing.stop(path=str(trace_path))
        db.session.add(
            Evidence(
                test_result_id=result.id,
                evidence_type="trace",
                file_path=str(trace_path),
                evidence_metadata={},
            )
        )
    except Exception:  # noqa: BLE001
        pass

    for video in (scenario_dir / "videos").glob("*.webm"):
        db.session.add(
            Evidence(
                test_result_id=result.id,
                evidence_type="video",
                file_path=str(video),
                evidence_metadata={},
            )
        )


def _run_analysis(campaign_id: int, scenario_ids=None) -> None:
    """FR-36 : analyse IA présentée comme hypothèse, pas comme preuve."""
    from . import agent

    if not agent.is_configured():
        return
    campaign = db.session.get(TestCampaign, campaign_id)
    if (campaign.target.configuration or {}).get("credentials"):
        return
    results = (
        TestResult.query.join(TestScenario)
        .filter(
            TestScenario.campaign_id == campaign_id,
            TestResult.status.in_(["FAILED", "ERROR", "BLOCKED"]),
            *([TestResult.scenario_id.in_(scenario_ids)] if scenario_ids is not None else []),
        )
        .all()
    )
    for result in results:
        try:
            payload = json.dumps(
                {
                    "scenario": result.scenario.title,
                    "status": result.status,
                    "summary": result.actual_result,
                    "steps": [
                        {key: value for key, value in step.items() if key not in ("page_state", "screenshot")}
                        for step in result.step_outcomes or []
                    ],
                },
                ensure_ascii=False,
            )
            data = agent.chat_json(
                system=(
                    "Tu analyses des échecs de tests E2E. Réponds en JSON : "
                    '{"explanation": "...", "hypothesis": "...", "confidence": "low|medium|high"}. '
                    "L'explanation décrit les faits observés ; la hypothesis est une cause "
                    "possible NON confirmée. En français."
                ),
                user=payload,
            )
            if isinstance(data, dict):
                result.analysis = json.dumps(data, ensure_ascii=False)
                db.session.commit()
        except agent.AgentError:
            continue


def extract_scenario_json(steps) -> str:
    """Utilitaire de débogage : sérialise les étapes d'un scénario."""
    return json.dumps(
        [
            {"order": s.step_order, "action": s.action, "parameters": s.parameters}
            for s in steps
        ],
        ensure_ascii=False,
    )
