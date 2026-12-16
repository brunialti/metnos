#!/usr/bin/env bash
# /opt/metnos/install/download_models.sh
#
# Scarica i modelli ML necessari a Metnos nei dati dell'istanza.
# Idempotente: se il file esiste e ha sha256 corretto, salta.
# Se il manifest dichiara `<TBD-on-download>`, scarica e stampa lo sha256
# perche' venga incollato nel manifest al primo run.
#
# Modelli scaricati:
#   1. SigLIP-base-patch16-224 (Xenova ONNX, quantized int8)
#      → $MODELS_DIR/siglip/
#   2. InsightFace buffalo_l (RetinaFace det_10g + ArcFace w600k_r50)
#      → $MODELS_DIR/face/
#   3. recaptcha-classification-57k by DannyLuna (YOLO ONNX, MIT): the public
#      classifier of reCAPTCHA 3x3 image tiles → $MODELS_DIR/captcha-grid/.
#      Only when named. Without it every image grid is left to the person.
#
# MODELS_DIR deriva da METNOS_MODELS_DIR, default <user_data>/models.
#
# Nota: il modello text-embedding (MiniLM/BGE) e' usato in-process via il
# backend embedding (ai_backend). Su un'installazione condivisa puo' essere
# gia' presente (env METNOS_EMBEDDING_MODEL_DIR); su install ex-novo va
# fornito/scaricato a parte. Questo script scarica solo SigLIP + face.
#
# Uso:
#   ./download_models.sh           # scarica SigLIP + face
#   ./download_models.sh --dry-run # stampa cosa farebbe, non scarica
#   ./download_models.sh siglip    # solo SigLIP
#   ./download_models.sh face      # solo face pack
#   ./download_models.sh captcha-grid  # solo classificatore delle griglie CAPTCHA
#
# Requisiti: curl, sha256sum, unzip.

set -euo pipefail

DRY_RUN=0
TARGETS=()
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=1 ;;
        siglip|face|captcha-grid) TARGETS+=("$arg") ;;
        -h|--help)
            echo "Usage: bash install/download_models.sh [--dry-run] [siglip|face|captcha-grid ...]"
            echo "Defaults to siglip and face. The image-grid classifier is optional."
            exit 0
            ;;
        *)
            echo "Unknown argument: $arg" >&2
            exit 1
            ;;
    esac
done
[[ ${#TARGETS[@]} -eq 0 ]] && TARGETS=(siglip face)

# Same default as runtime/config.py, independent of the sealed source tree.
MODELS_DIR="${METNOS_MODELS_DIR:-${METNOS_USER_DATA:-$HOME/.local/share/metnos}/models}"
SIGLIP_DIR="${MODELS_DIR}/siglip"
FACE_DIR="${MODELS_DIR}/face"
GRID_DIR="${MODELS_DIR}/captcha-grid"

# ── Helper ───────────────────────────────────────────────────────────

log() { printf '[download_models] %s\n' "$*"; }
err() { printf '[download_models] ERROR: %s\n' "$*" >&2; }

# Esegue argv DIRETTAMENTE (niente `eval`: i path derivano da env
# METNOS_MODELS_DIR controllabile dall'utente → eval = injection). I caller
# passano gli argomenti separati, non una stringa shell.
run_or_print() {
    if [[ $DRY_RUN -eq 1 ]]; then
        printf '  [dry-run] %s\n' "$*"
    else
        "$@"
    fi
}

ensure_dir() {
    local d="$1"
    if [[ ! -d "$d" ]]; then
        log "mkdir -p $d"
        run_or_print mkdir -p "$d"
    fi
}

# Scarica un file solo se manca o sha256 diverso. Stampa lo sha256
# osservato a fine download per permettere di aggiornare il manifest.
fetch() {
    local url="$1"
    local dest="$2"
    local expected_sha="${3:-}"

    if [[ -f "$dest" ]]; then
        if [[ -n "$expected_sha" && "$expected_sha" != "<TBD-on-download>" && "$expected_sha" != "<TBD-on-extract>" ]]; then
            local actual
            actual=$(sha256sum "$dest" | awk '{print $1}')
            if [[ "$actual" == "$expected_sha" ]]; then
                log "skip $dest (sha256 ok)"
                return 0
            else
                log "SHA-256 mismatch for $dest, retrying download"
                run_or_print rm -f "$dest"
            fi
        else
            log "skip $dest (already present, SHA-256 pending)"
            local actual
            [[ $DRY_RUN -eq 0 ]] && {
                actual=$(sha256sum "$dest" | awk '{print $1}')
                log "  Computed SHA-256 = $actual"
            }
            return 0
        fi
    fi

    # Solo https, e nessun downgrade su redirect (--proto-redir '=https'):
    # questi blob vengono eseguiti/firmati, un MITM su http sarebbe RCE.
    case "$url" in
        https://*) : ;;
        *) err "HTTPS is required: $url"; return 1 ;;
    esac
    if [[ -z "$expected_sha" || "$expected_sha" == "<TBD-on-download>" || "$expected_sha" == "<TBD-on-extract>" ]]; then
        log "  ! No expected SHA-256 for $dest. Integrity NOT verified (TOFU)."
    fi
    log "GET $url → $dest"
    run_or_print curl -fL --proto '=https' --proto-redir '=https' \
        --progress-bar --output "$dest.partial" "$url"
    run_or_print mv "$dest.partial" "$dest"

    if [[ $DRY_RUN -eq 0 ]]; then
        local actual
        actual=$(sha256sum "$dest" | awk '{print $1}')
        log "  sha256 = $actual"
        if [[ -n "$expected_sha" && "$expected_sha" != "<TBD-on-download>" && "$actual" != "$expected_sha" ]]; then
            err "SHA-256 mismatch for $dest"
            err "  expected: $expected_sha"
            err "  received: $actual"
            return 1
        fi
    fi
}

# ── SigLIP ───────────────────────────────────────────────────────────

download_siglip() {
    log "=== SigLIP (Xenova ONNX, quantized int8) ==="
    ensure_dir "$SIGLIP_DIR"

    local base="https://huggingface.co/Xenova/siglip-base-patch16-224/resolve/main"

    fetch "$base/onnx/text_model_quantized.onnx"   "$SIGLIP_DIR/text_model_quantized.onnx"   "<TBD-on-download>"
    fetch "$base/onnx/vision_model_quantized.onnx" "$SIGLIP_DIR/vision_model_quantized.onnx" "<TBD-on-download>"
    fetch "$base/tokenizer.json"                   "$SIGLIP_DIR/tokenizer.json"              "<TBD-on-download>"
    fetch "$base/tokenizer_config.json"            "$SIGLIP_DIR/tokenizer_config.json"       "<TBD-on-download>"
    fetch "$base/preprocessor_config.json"         "$SIGLIP_DIR/preprocessor_config.json"    "<TBD-on-download>"
    fetch "$base/config.json"                      "$SIGLIP_DIR/config.json"                 "<TBD-on-download>"
    fetch "$base/special_tokens_map.json"          "$SIGLIP_DIR/special_tokens_map.json"     "<TBD-on-download>"
    fetch "$base/spiece.model"                     "$SIGLIP_DIR/spiece.model"                "<TBD-on-download>"

    log "SigLIP OK"
}

# ── Face (buffalo_l) ─────────────────────────────────────────────────

download_face() {
    log "=== Face pack (InsightFace buffalo_l) ==="
    ensure_dir "$FACE_DIR"

    local zip_url="https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip"
    local zip_dest="$FACE_DIR/buffalo_l.zip"

    fetch "$zip_url" "$zip_dest" "<TBD-on-download>"

    if [[ ! -f "$FACE_DIR/det_10g.onnx" || ! -f "$FACE_DIR/w600k_r50.onnx" ]]; then
        log "unzip $zip_dest → $FACE_DIR (only det_10g, w600k_r50)"
        # Estrazione selettiva per NOME esatto (basename) in -d FACE_DIR:
        # niente path-traversal possibile (entry arbitrarie ignorate).
        run_or_print unzip -o -j "$zip_dest" det_10g.onnx w600k_r50.onnx -d "$FACE_DIR"
    else
        log "skip unzip (det_10g.onnx + w600k_r50.onnx already present)"
    fi

    if [[ $DRY_RUN -eq 0 ]]; then
        for f in det_10g.onnx w600k_r50.onnx; do
            if [[ -f "$FACE_DIR/$f" ]]; then
                local sha
                sha=$(sha256sum "$FACE_DIR/$f" | awk '{print $1}')
                log "  $f sha256 = $sha"
            fi
        done
    fi

    log "Face pack OK"
}

# ── CAPTCHA image grid classifier ────────────────────────────────────

download_captcha_grid() {
    log "=== reCAPTCHA tile classifier (recaptcha-classification-57k) ==="
    ensure_dir "$GRID_DIR"
    local base="https://huggingface.co/DannyLuna/recaptcha-classification-57k/resolve/0c1ee9525510bdd7f9513737796d7d1ea47a6926"
    fetch "$base/recaptcha_classification_57k.onnx" "$GRID_DIR/recaptcha_classification_57k.onnx" \
        "4092e8917ee8c2963895d66ba10a97d6ef975c468a95858a8a7bd9e70681b65d"
    log "CAPTCHA grid classifier OK"
}

# ── Main ─────────────────────────────────────────────────────────────

ensure_dir "$MODELS_DIR"

for t in "${TARGETS[@]}"; do
    case "$t" in
        siglip) download_siglip ;;
        face)   download_face ;;
        captcha-grid) download_captcha_grid ;;
    esac
done

log "Done."
