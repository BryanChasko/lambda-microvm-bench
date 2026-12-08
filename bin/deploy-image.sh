#!/usr/bin/env bash
# Package the image files, upload them, and update the MicroVM image.
#
# Usage:
#   AWS_PROFILE_NAME=<profile> REGION=<region> ARTIFACT_BUCKET=<bucket> \
#   BUILD_ROLE_ARN=<role arn> S3_FILES_FS_ID=<fs-id> \
#   ./bin/deploy-image.sh ["what changed"]
#
# The first run creates the image (create-microvm-image). Later runs update it
# (update-microvm-image). Both send the same --additional-os-capabilities value.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_DIR="${IMAGE_DIR:-${SCRIPT_DIR}/../image}"
REGION="${REGION:-us-west-2}"
PROFILE="${AWS_PROFILE_NAME:?set AWS_PROFILE_NAME to a named AWS profile}"
IMAGE_NAME="${IMAGE_NAME:-lmb-bench-image}"
BASE_IMAGE_ARN="${BASE_IMAGE_ARN:-arn:aws:lambda:${REGION}:aws:microvm-image:al2023-1}"
BUILD_ROLE_ARN="${BUILD_ROLE_ARN:?set BUILD_ROLE_ARN to the image build role}"
ARTIFACT_BUCKET="${ARTIFACT_BUCKET:?set ARTIFACT_BUCKET to an existing bucket}"
ARTIFACT_KEY="${ARTIFACT_KEY:-bench/image.zip}"
S3_FILES_FS_ID="${S3_FILES_FS_ID:?set S3_FILES_FS_ID to the S3 Files file system id}"
DESCRIPTION="${1:-}"

# S3 Files mounts need CAP_SYS_ADMIN. An update without this flag can drop the
# capability, so every update sends it. The value is a JSON list.
OS_CAPS="${ADDITIONAL_OS_CAPABILITIES:-}"
if [[ -z "$OS_CAPS" ]]; then
	OS_CAPS='["ALL"]'
fi

ACCOUNT_ID="$(aws sts get-caller-identity --query Account --output text \
	--region "$REGION" --profile "$PROFILE")"
IMAGE_ARN="arn:aws:lambda:${REGION}:${ACCOUNT_ID}:microvm-image:${IMAGE_NAME}"

# Hook settings. The port must match HOOKS_PORT in the Dockerfile.
HOOKS_JSON='{"port":9000,
  "microvmImageHooks":{"validate":"ENABLED","validateTimeoutInSeconds":300,"ready":"ENABLED","readyTimeoutInSeconds":180},
  "microvmHooks":{"run":"ENABLED","runTimeoutInSeconds":60,"resume":"ENABLED","resumeTimeoutInSeconds":30,"suspend":"ENABLED","suspendTimeoutInSeconds":10,"terminate":"ENABLED","terminateTimeoutInSeconds":10}}'

# Build the environment JSON with python so quoting cannot break it.
ENV_JSON="$(python3 -c '
import json, sys
print(json.dumps({"S3_FILES_FS_ID": sys.argv[1], "HOOKS_PORT": "9000", "TTYD_PORT": "8080",
                  "MOUNT_POINT": "/home/coder", "STATE_DIR": "/opt/bench/state",
                  "VALIDATE_MARKER": "/opt/bench/state/validate.done"}))
' "$S3_FILES_FS_ID")"

echo "image:    ${IMAGE_NAME} (${REGION})"
echo "caps:     ${OS_CAPS}"
[[ -n "$DESCRIPTION" ]] && echo "change:   ${DESCRIPTION}"

# 1. Package. python3 zipfile avoids a dependency on the zip tool.
BUILD_DIR="$(mktemp -d)"
trap 'rm -rf "$BUILD_DIR"' EXIT
ZIP="${BUILD_DIR}/image.zip"
(cd "$IMAGE_DIR" && python3 -m zipfile -c "$ZIP" Dockerfile hooks_server.py bashrc tmux.conf)
echo "[1/3] packaged $(wc -c <"$ZIP") bytes"

# 2. Upload.
aws s3 cp "$ZIP" "s3://${ARTIFACT_BUCKET}/${ARTIFACT_KEY}" \
	--region "$REGION" --profile "$PROFILE" >/dev/null
echo "[2/3] uploaded to s3://${ARTIFACT_BUCKET}/${ARTIFACT_KEY}"

# 3. Update the image, then poll until the build ends or 10 minutes pass.
if aws lambda-microvms get-microvm-image --image-identifier "$IMAGE_ARN" \
	--region "$REGION" --profile "$PROFILE" >/dev/null 2>&1; then
	VERB=update
else
	VERB=create
fi
echo "[3/3] ${VERB} ${IMAGE_ARN}"
if [[ "$VERB" == create ]]; then
	# The capability flag only takes effect if it is set here, at creation.
	aws lambda-microvms create-microvm-image \
		--name "$IMAGE_NAME" \
		--base-image-arn "$BASE_IMAGE_ARN" \
		--build-role-arn "$BUILD_ROLE_ARN" \
		--code-artifact "uri=s3://${ARTIFACT_BUCKET}/${ARTIFACT_KEY}" \
		--additional-os-capabilities "$OS_CAPS" \
		--logging "cloudWatch={logGroup=/aws/lambda-microvms/${IMAGE_NAME}}" \
		--hooks "$HOOKS_JSON" \
		--environment-variables "$ENV_JSON" \
		--region "$REGION" --profile "$PROFILE" >/dev/null
else
	aws lambda-microvms update-microvm-image \
		--image-identifier "$IMAGE_ARN" \
		--base-image-arn "$BASE_IMAGE_ARN" \
		--build-role-arn "$BUILD_ROLE_ARN" \
		--code-artifact "uri=s3://${ARTIFACT_BUCKET}/${ARTIFACT_KEY}" \
		--additional-os-capabilities "$OS_CAPS" \
		--hooks "$HOOKS_JSON" \
		--environment-variables "$ENV_JSON" \
		--region "$REGION" --profile "$PROFILE" >/dev/null
fi

# Sleep first: right after an update the image can still report the old UPDATED state.
for _ in $(seq 1 60); do
	sleep 10
	STATE="$(aws lambda-microvms get-microvm-image --image-identifier "$IMAGE_ARN" \
		--query 'state' --output text --region "$REGION" --profile "$PROFILE")"
	case "$STATE" in
	UPDATED | CREATED | ACTIVE)
		echo "[3/3] image ${VERB}d (${STATE})"
		exit 0
		;;
	UPDATE_FAILED | CREATE_FAILED | FAILED)
		echo "[3/3] image ${VERB} FAILED (${STATE}). Logs: aws logs tail /aws/lambda-microvms/${IMAGE_NAME} --since 10m" >&2
		exit 1
		;;
	esac
done
echo "[3/3] TIMEOUT: build did not finish in 10 minutes" >&2
exit 2
