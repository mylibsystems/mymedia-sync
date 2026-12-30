#!/usr/bin/env bash
# platform.sh — cross-platform (macOS + Linux/Xubuntu) compatibility layer.
#
# Sourced by config.sh (which every other script sources). It abstracts away the
# few places where the pipeline used macOS-only tools so the exact same code runs
# on both platforms:
#
#   * OS detection            → $OS_NAME  (macos | linux | unknown)
#   * logical CPU count       → cpu_count()          (sysctl ⇄ nproc)
#   * image conversion/scaling → image_to_jpeg / image_scale_jpeg / image_dimensions
#                                (Apple `sips` ⇄ ImageMagick `magick`/`convert`)
#
# Never executed directly; only sourced.

# ---------------------------------------------------------------------------
# OS detection
# ---------------------------------------------------------------------------
case "$OSTYPE" in
    darwin*) OS_NAME="macos" ;;
    linux*)  OS_NAME="linux" ;;
    *)       OS_NAME="unknown" ;;
esac
export OS_NAME

# ---------------------------------------------------------------------------
# Logical CPU count (used for MAX_PARALLEL_JOBS)
# ---------------------------------------------------------------------------
cpu_count() {
    local n=""
    if [[ "$OS_NAME" == "macos" ]]; then
        n=$(sysctl -n hw.logicalcpu 2>/dev/null)
    else
        n=$(nproc 2>/dev/null)
    fi
    # getconf is a POSIX fallback available on both platforms
    [[ -z "$n" ]] && n=$(getconf _NPROCESSORS_ONLN 2>/dev/null)
    if ! [[ "$n" =~ ^[0-9]+$ ]] || (( n < 1 )); then
        n=4
    fi
    echo "$n"
}

# ---------------------------------------------------------------------------
# ImageMagick helpers (Linux path / non-macOS fallback)
# ---------------------------------------------------------------------------
# Return the ImageMagick convert binary name ("magick" on IM7, "convert" on IM6).
# Profiles ImageMagick drops from what it writes: everything but the colour profile (see image_to_jpeg).
IM_DROP_METADATA='!icc,!icm,*'
_im_convert_bin() {
    if command -v magick &>/dev/null; then echo "magick"
    elif command -v convert &>/dev/null; then echo "convert"
    fi
}
# Run ImageMagick identify (IM7 "magick identify" or IM6 "identify").
_im_identify() {
    if command -v magick &>/dev/null; then magick identify "$@"
    elif command -v identify &>/dev/null; then identify "$@"
    else return 1
    fi
}

# ---------------------------------------------------------------------------
# image_to_jpeg <input> <output> <quality 0-100>
# ---------------------------------------------------------------------------
# Convert any supported image (JPEG/PNG/HEIC/RAW/TIFF/…) to a JPEG at the given
# quality. EXIF is intentionally NOT preserved here — callers restore metadata
# from the original with exiftool afterwards (matches the macOS `sips` flow).
image_to_jpeg() {
    local in="$1" out="$2" q="$3"
    if [[ "$OS_NAME" == "macos" ]] && command -v sips &>/dev/null; then
        sips -s format jpeg --setProperty formatOptions "$q" "$in" --out "$out"
    else
        local im; im="$(_im_convert_bin)"
        if [[ -z "$im" ]]; then
            echo "[ERROR] No image converter found. Install ImageMagick (make setup)." >&2
            return 1
        fi
        # jpg: prefix forces JPEG output regardless of the staged file's extension.
        # ImageMagick never carries the metadata: it cannot read an EXIF block larger than one JPEG segment
        # (64 KB: OM-1 maker notes) and writes it back damaged. exiftool restores it from the source afterwards.
        "$im" "${in}[0]" +profile "$IM_DROP_METADATA" -quality "$q" "jpg:${out}"
    fi
}

# ---------------------------------------------------------------------------
# image_scale_jpeg <input> <output> <longest_edge_px> <quality 0-100>
# ---------------------------------------------------------------------------
# Downscale so the longest edge is <= longest_edge_px, then write JPEG. Never
# upscales (matches how the portable-photo path guards against enlarging).
image_scale_jpeg() {
    local in="$1" out="$2" edge="$3" q="$4"
    if [[ "$OS_NAME" == "macos" ]] && command -v sips &>/dev/null; then
        sips -Z "$edge" -s format jpeg --setProperty formatOptions "$q" "$in" --out "$out"
    else
        local im; im="$(_im_convert_bin)"
        if [[ -z "$im" ]]; then
            echo "[ERROR] No image converter found. Install ImageMagick (make setup)." >&2
            return 1
        fi
        # The trailing '>' makes -resize shrink-only (never enlarge).
        "$im" "${in}[0]" -resize "${edge}x${edge}>" +profile "$IM_DROP_METADATA" -quality "$q" "jpg:${out}"
    fi
}

# ---------------------------------------------------------------------------
# image_auto_orient <file>
# ---------------------------------------------------------------------------
# Bake the EXIF orientation into the pixels so the image displays correctly on
# every viewer (including ones that ignore the orientation tag, e.g. the
# portable player), then normalise the Orientation tag to 1. Must be called
# AFTER metadata has been restored from the source (the restore re-imports the
# original — possibly rotated — Orientation tag).
#   * macOS: `sips` already rotates the pixels while converting, so the restored
#     tag is stale — just reset it to normal without rotating again.
#   * Linux: the orientation is read with exiftool and the pixels are turned by an
#     explicit ImageMagick operation; the metadata is then written back by exiftool
#     from the file as it was. `mogrify -auto-orient` is not used: ImageMagick cannot
#     read an EXIF block larger than one JPEG segment (64 KB, e.g. OM-1 maker notes),
#     so it left such photos unrotated and wrote their metadata back damaged.
#     A file with no rotation to apply is not rewritten at all.
# Returns 1 (file left as it was) when the rotation could not be applied.
image_auto_orient() {
    local f="$1"
    if [[ "$OS_NAME" == "macos" ]] && command -v sips &>/dev/null; then
        exiftool -m -overwrite_original -n -Orientation=1 "$f" 2>/dev/null || true
    else
        local im o tmp; local -a op
        im="$(_im_convert_bin)"
        [[ -n "$im" ]] || return 0
        o="$(exiftool -m -n -s3 -IFD0:Orientation "$f" 2>/dev/null | head -1)"
        case "$o" in
            2) op=(-flop) ;;      3) op=(-rotate 180) ;; 4) op=(-flip) ;;      5) op=(-transpose) ;;
            6) op=(-rotate 90) ;; 7) op=(-transverse) ;; 8) op=(-rotate 270) ;;
            *) return 0 ;;
        esac
        tmp="${f}.orient.jpg"
        if "$im" "$f" "${op[@]}" +profile "$IM_DROP_METADATA" "jpg:${tmp}" 2>/dev/null && [[ -s "$tmp" ]] \
           && exiftool -m -q -overwrite_original -n -TagsFromFile "$f" -all:all -IFD1:all= -IFD0:Orientation=1 "$tmp" 2>/dev/null \
           && [[ "$(exiftool -m -n -s3 -IFD0:Orientation "$tmp" 2>/dev/null | head -1)" == "1" ]]; then
            mv -f "$tmp" "$f"
        else
            rm -f "$tmp" "${tmp}_original"
            echo "[WARN] orientation $o not applied: $f" >&2
            return 1
        fi
    fi
}

# ---------------------------------------------------------------------------
# image_dimensions <input>  → echoes "WIDTH HEIGHT"
# ---------------------------------------------------------------------------
image_dimensions() {
    local in="$1"
    if [[ "$OS_NAME" == "macos" ]] && command -v sips &>/dev/null; then
        local w h
        w=$(sips -g pixelWidth  "$in" 2>/dev/null | awk '/pixelWidth/  {print $2}')
        h=$(sips -g pixelHeight "$in" 2>/dev/null | awk '/pixelHeight/ {print $2}')
        echo "${w:-0} ${h:-0}"
    else
        local dims
        dims="$(_im_identify -format '%w %h' "${in}[0]" 2>/dev/null)"
        echo "${dims:-0 0}"
    fi
}
