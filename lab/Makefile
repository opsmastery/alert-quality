# aqa-lab. Run on the lab host from this folder.
# An empty DOCKER_CONFIG keeps compose from calling a credsStore helper the host may not have.
COMPOSE := DOCKER_CONFIG="$(CURDIR)/.docker-empty" podman compose
KEY := secrets/pd-routing-key

.PHONY: up down status check logs

# Alertmanager starts only once the PagerDuty routing key is in place, so missing-key
# errors never show up as delivery failures in the data aqa reads.
up: check
	mkdir -p data/sd secrets .docker-empty
	$(COMPOSE) up -d --build noisemaker prometheus
	@if [ -s $(KEY) ]; then $(COMPOSE) up -d alertmanager; \
	else echo "No $(KEY) yet: Alertmanager not started. See README.md, step 1."; fi

down:
	$(COMPOSE) down

status:
	$(COMPOSE) ps
	@ls -l data 2>/dev/null || true

check:
	podman run --rm --entrypoint promtool -v "$(CURDIR)/prometheus:/p:ro" docker.io/prom/prometheus:v3.5.0 check rules /p/rules/aqa-lab.yml
	podman run --rm --entrypoint amtool -v "$(CURDIR)/alertmanager:/a:ro" docker.io/prom/alertmanager:v0.28.1 check-config /a/alertmanager.yml

logs:
	$(COMPOSE) logs --tail 50
