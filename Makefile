override AP_COMPOSE := docker compose -p agentproof -f docker-compose.yml

.PHONY: up down seed-demo eval-demo self-test ensure-clean ensure-compose-isolation ensure-human-gate test-unit test-integration

up: ensure-compose-isolation
	$(AP_COMPOSE) up --build -d --wait

down: ensure-compose-isolation
	$(AP_COMPOSE) down

seed-demo: ensure-compose-isolation
	$(AP_COMPOSE) run --rm --no-deps api python -m agentproof.seed_demo

ensure-clean:
	@test -z "$$(git status --porcelain=v1 --untracked-files=all)" || (echo "Refusing revision-bound evidence from a dirty or untracked Git worktree." && exit 2)
	@git rev-parse --verify HEAD >/dev/null

ensure-compose-isolation:
	@if env | grep -Eq '^(DATABASE_URL|ARTIFACT_ROOT|COMPOSE_PROJECT_NAME|COMPOSE_FILE|COMPOSE_PROFILES|COMPOSE_ENV_FILES)=' >/dev/null; then echo "Refusing pinned Compose operation while ambient database, Artifact, or Compose variables are set; unset them first (values were not printed)."; exit 2; fi
	@if test -f .env && grep -Eq '^[[:space:]]*(export[[:space:]]+)?(COMPOSE_PROJECT_NAME|COMPOSE_FILE|COMPOSE_PROFILES|COMPOSE_ENV_FILES)[[:space:]]*=' .env >/dev/null; then echo "Refusing pinned Compose operation because .env contains Compose control variables; remove those names first (values were not printed)."; exit 2; fi
	@$(AP_COMPOSE) config --format json | python -c 'import json,sys; from urllib.parse import unquote,urlsplit; c=json.load(sys.stdin); apps=("migrate","api","worker-control","worker-runner","scheduler"); p=c["services"]["postgres"]["environment"]; db=c["services"]["api"]["environment"]["DATABASE_URL"]; u=urlsplit(db); mounts=lambda service,target:[v for v in c["services"][service].get("volumes",[]) if v.get("target")==target]; valid=(c.get("name")=="agentproof" and u.scheme=="postgresql+psycopg" and u.hostname=="postgres" and u.port==5432 and unquote(u.username or "")==p.get("POSTGRES_USER")=="agentproof" and unquote(u.password or "")==p.get("POSTGRES_PASSWORD")=="agentproof" and unquote(u.path.lstrip("/"))==p.get("POSTGRES_DB")=="agentproof" and not u.query and not u.fragment and c.get("volumes",{}).get("artifact-data",{}).get("name")=="agentproof_artifact-data" and c.get("volumes",{}).get("postgres-data",{}).get("name")=="agentproof_postgres-data" and all(c["services"][s]["environment"].get("DATABASE_URL")==db and c["services"][s]["environment"].get("ARTIFACT_ROOT")=="/data/artifacts" and len(mounts(s,"/data/artifacts"))==1 and mounts(s,"/data/artifacts")[0].get("type")=="volume" and mounts(s,"/data/artifacts")[0].get("source")=="artifact-data" and not mounts(s,"/data/artifacts")[0].get("read_only",False) for s in apps) and len(mounts("postgres","/var/lib/postgresql/data"))==1 and mounts("postgres","/var/lib/postgresql/data")[0].get("type")=="volume" and mounts("postgres","/var/lib/postgresql/data")[0].get("source")=="postgres-data"); raise SystemExit(0 if valid else "Refusing Compose model that is not bound to the pinned postgres and named data volumes.")'

ensure-human-gate:
	@set -eu; actor_id="$${FIXTURE_REVIEWER_ACTOR_ID-}"; test "$${ACK_SYNTHETIC_FIXTURE_REVIEW-}" = "yes" || (echo "After a real maintainer reviews the exact fixture, 10 source cases, and checksum, set ACK_SYNTHETIC_FIXTURE_REVIEW=yes; automation must not attest this Human Gate." && exit 2); test -n "$$actor_id" || (echo "Set FIXTURE_REVIEWER_ACTOR_ID to the real maintainer's opaque external identity reference; automation must not invent one." && exit 2); printf '%s' "$$actor_id" | grep -Eq '^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$$' || (echo "FIXTURE_REVIEWER_ACTOR_ID is not a valid opaque identity reference." && exit 2)

eval-demo: ensure-clean ensure-compose-isolation ensure-human-gate
	@set -eu; \
	fixture_reviewer_actor_id="$${FIXTURE_REVIEWER_ACTOR_ID}"; \
	code_sha=$$(git rev-parse HEAD); \
	app_image=agentproof-app:git-$$code_sha; \
	pending_image_id=sha256:$$(printf '%064d' 0); \
	AGENTPROOF_CODE_SHA=$$code_sha AGENTPROOF_IMAGE_DIGEST=$$pending_image_id AGENTPROOF_APP_IMAGE=$$app_image $(AP_COMPOSE) build api demo-http-target; \
	image_id=$$(docker image inspect --format '{{.Id}}' "$$app_image"); \
	printf '%s\n' "$$image_id" | grep -Eq '^sha256:[0-9a-f]{64}$$'; \
	AGENTPROOF_CODE_SHA=$$code_sha AGENTPROOF_IMAGE_DIGEST=$$image_id AGENTPROOF_APP_IMAGE=$$app_image $(AP_COMPOSE) up --no-build -d --wait; \
	for service in migrate api worker-control worker-runner scheduler; do \
		container_id=$$(AGENTPROOF_CODE_SHA=$$code_sha AGENTPROOF_IMAGE_DIGEST=$$image_id AGENTPROOF_APP_IMAGE=$$app_image $(AP_COMPOSE) ps --all -q $$service); \
		test -n "$$container_id"; \
		test "$$(docker inspect --format '{{.Config.Image}}' "$$container_id")" = "$$app_image"; \
		test "$$(docker inspect --format '{{.Image}}' "$$container_id")" = "$$image_id"; \
		docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$$container_id" | grep -Fx "AGENTPROOF_CODE_SHA=$$code_sha" >/dev/null; \
		docker inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$$container_id" | grep -Fx "AGENTPROOF_IMAGE_DIGEST=$$image_id" >/dev/null; \
	done; \
	AGENTPROOF_CODE_SHA=$$code_sha AGENTPROOF_IMAGE_DIGEST=$$image_id AGENTPROOF_APP_IMAGE=$$app_image $(AP_COMPOSE) run --rm --no-deps -e AGENTPROOF_CODE_SHA=$$code_sha -e AGENTPROOF_IMAGE_DIGEST=$$image_id api python -m agentproof.day7_demo --acknowledge-synthetic-fixture-review --fixture-reviewer-actor-id "$$fixture_reviewer_actor_id" --output-root /data/artifacts/public/day7-demo

self-test: ensure-clean ensure-compose-isolation
	@set -eu; \
	code_sha=$$(git rev-parse HEAD); \
	app_image=agentproof-app:self-test-git-$$code_sha; \
	pending_image_id=sha256:$$(printf '%064d' 0); \
	AGENTPROOF_CODE_SHA=$$code_sha AGENTPROOF_IMAGE_DIGEST=$$pending_image_id AGENTPROOF_APP_IMAGE=$$app_image $(AP_COMPOSE) build api; \
	image_id=$$(docker image inspect --format '{{.Id}}' "$$app_image"); \
	printf '%s\n' "$$image_id" | grep -Eq '^sha256:[0-9a-f]{64}$$'; \
	generation_id=self-test-$$code_sha-$${image_id#sha256:}; \
	volume_identity=$$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}|{{index .Labels "com.docker.compose.volume"}}' agentproof_artifact-data 2>/dev/null || true); \
	test "$$volume_identity" = 'agentproof|artifact-data' || { printf '%s\n' 'The trusted agentproof_artifact-data Compose volume is missing or has unexpected provenance. Run make up first.' >&2; exit 1; }; \
	docker run --rm --network none --read-only --cap-drop ALL --security-opt no-new-privileges:true --tmpfs /tmp:rw,noexec,nosuid,size=16m --mount type=volume,src=agentproof_artifact-data,dst=/data/artifacts -e AGENTPROOF_CODE_SHA=$$code_sha -e AGENTPROOF_IMAGE_DIGEST=$$image_id $$image_id python -m agentproof.day7_self_test --code-sha $$code_sha --image-digest $$image_id --generation-id $$generation_id --output-root /data/artifacts/public/day7-self-test

test-unit:
	python -m pytest -q tests/unit

test-integration:
	python -m pytest -q tests/integration
