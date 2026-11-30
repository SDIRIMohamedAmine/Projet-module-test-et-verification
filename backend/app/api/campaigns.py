"""API campagnes : création, exploration, génération de scénarios, statut."""
from flask import Blueprint, current_app, jsonify, request

from ..models import ExplorationPage, TargetApplication, TestCampaign, db
from ..services.explorer import explore_campaign
from ..services import agent
from ..services.code_source import SourceError
from ..services.github_source import public_repository
from ..services.local_source import allowed_roots, local_directory
from ..services.scenario_generator import generate_scenarios_for_campaign, propose_scenarios_for_campaign
from ..tasks import run_in_background

bp = Blueprint("campaigns", __name__)


def _campaign_dict(c: TestCampaign, detail: bool = False) -> dict:
    data = {
        "id": c.id,
        "target_application_id": c.target_application_id,
        "target_name": c.target.name if c.target else None,
        "base_url": c.target.base_url if c.target else None,
        "objective": c.objective,
        "status": c.status,
        "task_stage": c.task_stage,
        "task_message": c.task_message,
        "task_progress": c.task_progress,
        "error_message": c.error_message,
        "started_at": c.started_at.isoformat() if c.started_at else None,
        "finished_at": c.finished_at.isoformat() if c.finished_at else None,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "configuration_snapshot": c.configuration_snapshot or {},
    }
    if detail:
        data["pages"] = [
            {
                "id": p.id,
                "url": p.url,
                "title": p.title,
                "depth": p.depth,
                "exploration_status": p.exploration_status,
                "elements_count": len(p.discovered_elements or []),
                "console_errors": p.console_errors or [],
                "failed_requests": p.failed_requests or [],
            }
            for p in sorted(c.pages, key=lambda x: x.id)
        ]
        data["scenario_counts"] = {
            "total": len(c.scenarios),
            "pending": sum(1 for s in c.scenarios if s.approval_status == "pending"),
            "approved": sum(1 for s in c.scenarios if s.approval_status == "approved"),
        }
    return data


@bp.post("/targets/<int:target_id>/campaigns")
def create_campaign(target_id):
    target = db.session.get(TargetApplication, target_id)
    if not target:
        return jsonify({"error": "Cible introuvable"}), 404
    data = request.get_json(silent=True) or {}
    objective = (data.get("objective") or "").strip()
    repo_url = data.get("repository_url") or ""
    source_path = data.get("source_path") or ""
    mode = data.get("generation_mode", "objective")
    if mode not in ("objective", "proposals"):
        return jsonify({"error": "Mode de génération invalide."}), 400
    if repo_url and source_path:
        return jsonify({"error": "Indiquez un dépôt GitHub ou un dossier local, pas les deux."}), 400
    source_config = {}
    try:
        if repo_url:
            if not isinstance(repo_url, str):
                return jsonify({"error": "URL GitHub invalide."}), 400
            repository = {"kind": "github", "url": public_repository(repo_url)}
            source_config = {"repository": repository, "generation_mode": mode}
        elif source_path:
            roots = allowed_roots(current_app.config.get("LOCAL_SOURCE_ROOTS"))
            repository = {"kind": "local", "path": local_directory(source_path, roots)}
            source_config = {"repository": repository, "generation_mode": mode}
    except SourceError as exc:
        return jsonify({"error": str(exc)}), 400
    if mode == "proposals" and not source_config:
        return jsonify({"error": "Un dépôt GitHub public ou un dossier local est requis pour proposer des scénarios."}), 400
    if source_config and mode == "objective" and not objective:
        return jsonify({"error": "Indiquez un objectif ou choisissez le mode Proposer des scénarios."}), 400

    config = dict(target.configuration or {})
    if data.get("limits"):
        config["limits"] = {**(config.get("limits") or {}), **data["limits"]}

    campaign = TestCampaign(
        target_application_id=target.id,
        objective=objective or None,
        status="created",
        task_stage="created",
        task_message="Campagne créée. Prêt pour l'exploration.",
        task_progress=0,
        configuration_snapshot={
            **source_config,
            "objective": objective,
            "limits": config.get("limits") or {},
            "extra_domains": config.get("extra_domains") or [],
            "exclude_url_patterns": config.get("exclude_url_patterns") or [],
            "constraints": config.get("constraints") or "",
            "allow_destructive_actions": config.get("allow_destructive_actions", False),
            "has_credentials": bool(config.get("credentials")),
        },
    )
    db.session.add(campaign)
    db.session.commit()
    return jsonify(_campaign_dict(campaign)), 201


@bp.get("/campaigns")
def list_campaigns():
    status_filter = request.args.get("status")
    query = TestCampaign.query.order_by(TestCampaign.created_at.desc())
    if status_filter:
        query = query.filter_by(status=status_filter)
    campaigns = query.limit(200).all()
    return jsonify([_campaign_dict(c) for c in campaigns])


@bp.get("/campaigns/<int:campaign_id>")
def get_campaign(campaign_id):
    campaign = db.session.get(TestCampaign, campaign_id)
    if not campaign:
        return jsonify({"error": "Campagne introuvable"}), 404
    return jsonify(_campaign_dict(campaign, detail=True))


@bp.post("/campaigns/<int:campaign_id>/explore")
def start_exploration(campaign_id):
    from flask import current_app

    campaign = db.session.get(TestCampaign, campaign_id)
    if not campaign:
        return jsonify({"error": "Campagne introuvable"}), 404
    if campaign.status in ("exploring", "generating", "executing"):
        return jsonify({"error": f"Une tâche est déjà en cours ({campaign.status})"}), 409

    # réinitialise les pages d'une éventuelle exploration précédente
    for page in list(campaign.pages):
        db.session.delete(page)
    campaign.status = "created"
    campaign.task_stage = "queued"
    campaign.task_message = "Exploration mise en file…"
    campaign.task_progress = 0
    db.session.commit()

    run_in_background(current_app._get_current_object(), campaign_id, explore_campaign)
    return jsonify(_campaign_dict(campaign)), 202


@bp.post("/campaigns/<int:campaign_id>/generate-scenarios")
def generate_scenarios(campaign_id):
    from flask import current_app

    campaign = db.session.get(TestCampaign, campaign_id)
    if not campaign:
        return jsonify({"error": "Campagne introuvable"}), 404
    if campaign.status not in ("explored", "scenarios_ready", "completed", "failed"):
        return jsonify({"error": "L'exploration doit être terminée avant de générer des scénarios"}), 409
    if not campaign.pages:
        return jsonify({"error": "Aucune page explorée"}), 409
    snapshot = campaign.configuration_snapshot or {}
    if snapshot.get("repository") and not agent.is_configured():
        return jsonify({"error": "Configurez GROQ_API_KEY pour générer des scénarios à partir du code source."}), 409
    selected_ids = []
    if snapshot.get("generation_mode") == "proposals":
        body = request.get_json(silent=True) or {}
        selected_ids = body.get("proposal_ids")
        valid_ids = {item["id"] for item in snapshot.get("proposals", [])}
        if (
            not isinstance(selected_ids, list) or not 1 <= len(selected_ids) <= 3
            or any(type(item) is not int or item not in valid_ids for item in selected_ids)
            or len(set(selected_ids)) != len(selected_ids)
        ):
            return jsonify({"error": "Sélectionnez entre une et trois propositions de cette campagne."}), 400

    if campaign.status == "scenarios_ready" and not request.args.get("force"):
        existing = [s for s in campaign.scenarios if s.approval_status != "deleted"]
        if existing:
            return jsonify(
                {"error": "Des scénarios existent déjà. Utilisez ?force=1 pour les régénérer."}
            ), 409

    # régénération = suppression des anciens scénarios
    if request.args.get("force"):
        for sc in list(campaign.scenarios):
            db.session.delete(sc)
        db.session.commit()
        campaign.status = "explored"

    campaign.status = "generating"
    campaign.task_stage = "generation"
    campaign.task_message = "Génération des scénarios…"
    campaign.task_progress = 30
    campaign.error_message = None
    if selected_ids:
        campaign.configuration_snapshot = {**snapshot, "selected_proposal_ids": selected_ids}
    db.session.commit()

    def job(cid):
        generate_scenarios_for_campaign(cid, selected_ids)

    run_in_background(current_app._get_current_object(), campaign_id, job)
    return jsonify(_campaign_dict(campaign)), 202


@bp.post("/campaigns/<int:campaign_id>/propose-scenarios")
def propose_scenarios(campaign_id):
    from flask import current_app

    campaign = db.session.get(TestCampaign, campaign_id)
    if not campaign:
        return jsonify({"error": "Campagne introuvable"}), 404
    if (campaign.configuration_snapshot or {}).get("generation_mode") != "proposals":
        return jsonify({"error": "Cette campagne n’utilise pas le mode propositions."}), 409
    if campaign.status not in ("explored", "failed") or not campaign.pages:
        return jsonify({"error": "Terminez l’exploration avant de demander des propositions."}), 409
    if not agent.is_configured():
        return jsonify({"error": "Configurez GROQ_API_KEY pour proposer des scénarios."}), 409

    campaign.status = "generating"
    campaign.task_stage = "proposals"
    campaign.task_progress = 30
    campaign.task_message = "Lecture du dépôt et recherche de scénarios…"
    campaign.error_message = None
    db.session.commit()
    run_in_background(current_app._get_current_object(), campaign_id, propose_scenarios_for_campaign)
    return jsonify(_campaign_dict(campaign)), 202


@bp.get("/campaigns/<int:campaign_id>/exploration")
def get_exploration(campaign_id):
    campaign = db.session.get(TestCampaign, campaign_id)
    if not campaign:
        return jsonify({"error": "Campagne introuvable"}), 404
    pages = ExplorationPage.query.filter_by(campaign_id=campaign_id).order_by(ExplorationPage.id).all()
    return jsonify(
        [
            {
                "id": p.id,
                "url": p.url,
                "title": p.title,
                "depth": p.depth,
                "exploration_status": p.exploration_status,
                "discovered_elements": p.discovered_elements or [],
                "console_errors": p.console_errors or [],
                "failed_requests": p.failed_requests or [],
            }
            for p in pages
        ]
    )
