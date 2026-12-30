# Makefile — orchestrator for the MyMedia Sync pipeline (macOS + Linux).
#
# Every command in the pipeline is exposed as a make target. Start with:
#
#     make setup      # install all dependencies on a fresh machine (mac or linux)
#     make check      # verify every required tool is present
#     make            # run the whole pipeline (Python app, no parameters)
#
# Pass a library root to any run target with MEDIA_PATH=/path/to/drive, e.g.
#
#     make sync   MEDIA_PATH=/Volumes/WD-ELEMENTS
#     make music  MEDIA_PATH=/mnt/media
#
# ---------------------------------------------------------------------------

SHELL := /bin/bash
.DEFAULT_GOAL := run

# Directory this Makefile lives in (so `make` works from anywhere).
ROOT := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))

# Optional library root passed through to sync.sh (UNSORTED + LIBRARY.* live here).
MEDIA_PATH ?=
MP := $(if $(strip $(MEDIA_PATH)),MEDIA_PATH=$(strip $(MEDIA_PATH)),)

# backup.sh / transfer.sh / convert.sh arguments (override on the command line).
SRC   ?=
DEST  ?=
LABEL ?= misc
MODE  ?= move
FILE  ?=
TIER  ?= desktop

# Portable profile for this run (settings.toml [profiles.<name>]); empty = [portable] profile.
PROFILE ?=
PF := $(if $(strip $(PROFILE)),--profile=$(strip $(PROFILE)),)

# Commit message for `make release` (Conventional Commits: feat -> minor, fix -> patch).
MSG   ?= fix: release local changes

.PHONY: run ingest verify dry-run test legacy-sync help setup check doctor build-ffmpeg sync camera downloads music movies tv photos \
        playlist backup transfer convert clean-raw stop release bump dist dist-check tag-baseline

# ---------------------------------------------------------------------------
run: ## Run the whole pipeline: scan/verify > ingest > backup > desktop > portable (settings.toml)
	@python3 -m mediasync $(PF)

sync: run ## Alias for `run`

verify: ## Same as run, but re-check every output deeply (ignores the verification cache)
	@python3 -m mediasync --verify

dry-run: ## Show the plan only; change nothing
	@python3 -m mediasync --dry-run

ingest: ## Only copy CAMERA + UNSORTED from the router to the local disk (copy only)
	@python3 -m mediasync --ingest-only

test: ## Run the Python test-suite (safety, UI layout, end-to-end, audio verification)
	@python3 -m unittest tests_py.test_safety tests_py.test_ui_layout tests_py.test_e2e tests_py.test_audio_verify tests_py.test_repair tests_py.test_counters tests_py.test_space tests_py.test_publish tests_py.test_dates tests_py.test_rotation tests_py.test_layout tests_py.test_camera_layout tests_py.test_tui_exit tests_py.test_imports tests_py.test_tv_overrides tests_py.test_loose_files tests_py.test_step_label tests_py.test_meta_backfill tests_py.test_library_folders tests_py.test_profiles tests_py.test_priority tests_py.test_orientation tests_py.test_orphans tests_py.test_changed

legacy-sync: ## The old bash-only pipeline (fallback)
	@bash "$(ROOT)/sync.sh" $(MP)

# ---- Release ---------------------------------------------------------------
release: ## Commit every change and push to master; GitHub Actions tests, bumps, builds and releases [MSG="feat: ..."]
	@git add -A
	@git diff --cached --quiet || git commit -q -m "$(MSG)"
	git pull --rebase --tags origin master
	git push origin HEAD:master
	@echo "Pushed. Watch the release: https://github.com/mylibsystems/mymedia-sync/actions/workflows/release.yml"

bump: ## Bump the version from the Conventional Commits, update CHANGELOG.md and tag (needs commitizen; CI runs it)
	cz bump --yes

dist: ## Build dist/mymedia-sync-<version>.tar.gz (git archive of HEAD) and its sha256
	@v=$$(sed -n 's/^__version__ = "\(.*\)"/\1/p' mediasync/__init__.py); mkdir -p dist; \
	git archive --format=tar.gz --prefix=mymedia-sync-$$v/ -o dist/mymedia-sync-$$v.tar.gz HEAD; \
	(cd dist && sha256sum mymedia-sync-$$v.tar.gz > mymedia-sync-$$v.tar.gz.sha256); \
	echo "built dist/mymedia-sync-$$v.tar.gz"

dist-check: ## Unpack the tarball into dist/check and smoke-test it (checksum, version, help, imports)
	@v=$$(sed -n 's/^__version__ = "\(.*\)"/\1/p' mediasync/__init__.py); \
	(cd dist && sha256sum -c mymedia-sync-$$v.tar.gz.sha256) && \
	mkdir -p dist/check && tar xzf dist/mymedia-sync-$$v.tar.gz --overwrite -C dist/check && \
	cd dist/check/mymedia-sync-$$v && test "$$(python3 -m mediasync --version)" = "$$v" && \
	$(MAKE) -s help >/dev/null && python3 -c "import mediasync.pipeline, mediasync.layout, mediasync.native" && \
	echo "dist-check OK ($$v)"

tag-baseline: ## One-time: tag v1.0.0 so version bumps ignore the history before automation
	git tag -a v1.0.0 -m "baseline: pre-automation release" 6845310 || echo "v1.0.0 already exists"
	git push origin v1.0.0

help: ## Show this help
	@echo "MyMedia Sync — pipeline orchestrator"
	@echo ""
	@echo "Usage: make <target> [MEDIA_PATH=/path/to/drive]"
	@echo ""
	@grep -E '^[a-zA-Z0-9_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| sort \
		| awk 'BEGIN{FS=":.*?## "}{printf "  \033[36m%-12s\033[0m %s\n",$$1,$$2}'

# ---- Environment -----------------------------------------------------------
setup: ## Install all dependencies for this OS (mac: brew, linux: apt)
	@bash "$(ROOT)/sync.sh" setup

check: ## Verify every required tool is installed (no changes)
	@SYNC_AUTOTEE=0 bash "$(ROOT)/sync.sh" doctor

doctor: check ## Alias for `check`

build-ffmpeg: ## Build local ffmpeg w/ libfdk_aac (Linux; nonfree, do NOT redistribute)
	@bash "$(ROOT)/build-ffmpeg.sh"

# ---- Pipeline --------------------------------------------------------------
camera: ## Import camera / SD-card photos only
	@bash "$(ROOT)/sync.sh" camera $(MP)

downloads: ## Import the downloads / inbox stage only
	@bash "$(ROOT)/sync.sh" downloads $(MP)

music: ## Import music only (FLAC + AAC, playlists)
	@bash "$(ROOT)/sync.sh" music $(MP)

movies: ## Movies only: inbox, desktop and portable copies [PROFILE=iphone6]
	@python3 -m mediasync movies $(PF)

tv: ## TV shows only: inbox, desktop and portable copies [PROFILE=iphone6]
	@python3 -m mediasync tv $(PF)

photos: ## Import photos only
	@bash "$(ROOT)/sync.sh" photos $(MP)

playlist: ## Regenerate per-album / per-artist M3U8 playlists (both tiers)
	@$(MP) bash -c 'source "$(ROOT)/config.sh"; source "$(ROOT)/playlist.sh"; \
		generate_music_playlists "$$DESKTOP_MUSIC_ROOT"  flac; \
		generate_music_playlists "$$PORTABLE_MUSIC_ROOT" m4a'

# ---- Backup / transfer -----------------------------------------------------
backup: ## Backup a library tree: make backup SRC=<dir> DEST=<dir> [LABEL=..] [MODE=move|export]
	@[[ -n "$(SRC)"  ]] || { echo "[ERROR] SRC=<sourceDir> is required" >&2; exit 1; }
	@[[ -n "$(DEST)" ]] || { echo "[ERROR] DEST=<destDir> is required" >&2; exit 1; }
	@bash "$(ROOT)/backup.sh" "$(SRC)" "$(DEST)" "$(LABEL)" "$(MODE)"

transfer: ## Move/copy one file: make transfer FILE=<file> DEST=<dir> [LABEL=..] [MODE=move|export]
	@[[ -n "$(FILE)" ]] || { echo "[ERROR] FILE=<sourceFile> is required" >&2; exit 1; }
	@[[ -n "$(DEST)" ]] || { echo "[ERROR] DEST=<destDir> is required" >&2; exit 1; }
	@bash "$(ROOT)/transfer.sh" "$(FILE)" "$(DEST)" "$(LABEL)" "$(MODE)"

convert: ## Convert one file: make convert FILE=<file> TIER=desktop|portable DEST=<dir>
	@[[ -n "$(FILE)" ]] || { echo "[ERROR] FILE=<file> is required" >&2; exit 1; }
	@[[ -n "$(DEST)" ]] || { echo "[ERROR] DEST=<destDir> is required" >&2; exit 1; }
	@bash "$(ROOT)/convert.sh" "$(FILE)" "$(TIER)" "$(DEST)"

# ---- Utilities -------------------------------------------------------------
clean-raw: ## Remove paired JPEGs (when RAW exists) and TIFF artifacts from PHOTOS source
	@bash "$(ROOT)/clean.sh"

stop: ## Kill any running import / ffmpeg jobs
	@bash "$(ROOT)/sync.sh" stop
