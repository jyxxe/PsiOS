# Fail fast when an external prerequisite is absent instead of a bare
# `command not found` from a later staging or attestation step.
require_attestation_tools() {
    command -v python3 >/dev/null 2>&1 || {
        echo "python3 is required to stage attestation inputs" >&2
        exit 2
    }
    command -v gh >/dev/null 2>&1 || {
        echo "GitHub CLI (gh) is required to verify build attestations" >&2
        exit 2
    }
}

# Name the optional proof inputs before staging anything: the snapshot helper
# would otherwise report them as a bare Python errno without their role.
validate_attestation_arguments() {
    if [[ $# -ge 1 && ! -f $1 ]]; then
        echo "provenance bundle is missing or not a regular file: $1" >&2
        exit 2
    fi
    if [[ $# -eq 2 && ! -f $2 ]]; then
        echo "trusted root is missing or not a regular file: $2" >&2
        exit 2
    fi
}

# Copy the artifact once so all verification steps read the same private bytes.
snapshot_attestation_file() {
    python3 -B "$(dirname "${BASH_SOURCE[0]}")/artifact_snapshot.py" "$1" "$2"
}

snapshot_attestation_arguments() {
    local -n snapshots=$1
    local work=$2
    shift 2
    if [[ $# -ge 1 ]]; then
        snapshot_attestation_file "$1" "$work/provenance.jsonl"
        snapshots+=("$work/provenance.jsonl")
    fi
    if [[ $# -eq 2 ]]; then
        snapshot_attestation_file "$2" "$work/trusted-root.jsonl"
        snapshots+=("$work/trusted-root.jsonl")
    fi
}

# Verify one file by its digest against a specific PsiOS main-branch workflow.
verify_core_attestation() {
    local workflow=$1 sha=$2 artifact=$3
    shift 3
    local repo=jyxxe/PsiOS
    local -a policy=(--repo "$repo" --signer-workflow "$repo/.github/workflows/$workflow"
        --source-ref refs/heads/main --source-digest "$sha" --deny-self-hosted-runners
        --predicate-type https://slsa.dev/provenance/v1)
    if [[ $# -ge 1 ]]; then policy+=(--bundle "$1"); fi
    if [[ $# -eq 2 ]]; then policy+=(--custom-trusted-root "$2"); fi
    gh attestation verify "$artifact" "${policy[@]}"
}
