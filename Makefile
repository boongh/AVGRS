.PHONY: beta-build beta-init beta-up beta-status beta-logs beta-test beta-backup beta-rehearse \
	beta-restore beta-down beta-connect beta-disconnect beta-preview beta-preview-down

export BACKUP

beta-build beta-init beta-up beta-status beta-logs beta-down beta-connect beta-disconnect \
  beta-preview beta-preview-down:
	python3 deploy/beta/manage.py $(@:beta-%=%)

beta-backup:
	python3 deploy/beta/manage.py backup $${BACKUP:+"$$BACKUP"}

beta-restore:
	python3 deploy/beta/manage.py restore "$${BACKUP:?Set BACKUP to a snapshot directory}"

beta-test:
	.venv/bin/python -m pytest tests/v025

beta-rehearse:
	AVGRS_RUN_BETA_COMPOSE=1 .venv/bin/python -m pytest tests/v025 -q
