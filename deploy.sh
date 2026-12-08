#!/usr/bin/env bash
# Deploy the reference browser terminal stack, then publish the frontend.
#
# Required environment:
#   AWS_PROFILE_NAME   named AWS CLI profile to use
#   AWS_REGION_NAME    region, for example us-west-2
#   IMAGE_ARN          full microvm-image ARN from the image build step
#   ALLOWED_SUBS       comma-separated Cognito sub values allowed to call the API
# Optional:
#   STACK_NAME         default bench-ref-dev
#   ENVIRONMENT        dev, staging, or prod (default dev)
#   CORS_ORIGIN        default "*"
#   GUIDED=1           run sam deploy --guided and prompt for each parameter
#
# Usage:
#   AWS_PROFILE_NAME=my-profile AWS_REGION_NAME=us-west-2 \
#   IMAGE_ARN=arn:aws:lambda:... ALLOWED_SUBS=abc-123 ./deploy.sh
#
# Secrets: none are read or written here. Sign-in uses Cognito.
set -euo pipefail

: "${AWS_PROFILE_NAME:?set AWS_PROFILE_NAME}"
: "${AWS_REGION_NAME:?set AWS_REGION_NAME}"
# empty on the first deploy; set it after bin/deploy-image.sh prints the ARN
IMAGE_ARN="${IMAGE_ARN:-}"
: "${ALLOWED_SUBS:?set ALLOWED_SUBS, or nobody can call the API}"

ENVIRONMENT="${ENVIRONMENT:-dev}"
STACK_NAME="${STACK_NAME:-bench-ref-${ENVIRONMENT}}"
CORS_ORIGIN="${CORS_ORIGIN:-*}"
# unique per region: <prefix>.auth.<region>.amazoncognito.com
COGNITO_DOMAIN_PREFIX="${COGNITO_DOMAIN_PREFIX:?set COGNITO_DOMAIN_PREFIX, for example bench-yourname}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BUILD_TEMPLATE="${HERE}/.aws-sam/build/template.yaml"
FRONTEND_DIST="${HERE}/frontend/dist"

for tool in sam aws python3; do
	command -v "$tool" >/dev/null || {
		echo "missing tool: $tool" >&2
		exit 1
	}
done

# Catch a broken kits file before it reaches the bucket.
python3 -m json.tool "${HERE}/config/kits.json" >/dev/null

echo "==> sam build"
sam build --template-file "${HERE}/template.yaml" --build-dir "${HERE}/.aws-sam/build" \
	--region "${AWS_REGION_NAME}" --profile "${AWS_PROFILE_NAME}"

echo "==> sam deploy (stack ${STACK_NAME})"
GUIDED_FLAG=""
if [[ "${GUIDED:-0}" == "1" ]]; then
	GUIDED_FLAG="--guided"
fi
# GUIDED_FLAG is empty or --guided. It is left unquoted on purpose so an empty value adds no argument.
# shellcheck disable=SC2086
sam deploy ${GUIDED_FLAG} \
	--template-file "${BUILD_TEMPLATE}" \
	--stack-name "${STACK_NAME}" \
	--region "${AWS_REGION_NAME}" \
	--profile "${AWS_PROFILE_NAME}" \
	--capabilities CAPABILITY_IAM CAPABILITY_NAMED_IAM \
	--resolve-s3 \
	--no-confirm-changeset \
	--no-fail-on-empty-changeset \
	--parameter-overrides \
	"Environment=${ENVIRONMENT}" \
	"ImageArn=${IMAGE_ARN}" \
	"AllowedSubs=${ALLOWED_SUBS}" \
	"CognitoDomainPrefix=${COGNITO_DOMAIN_PREFIX}" \
	"CorsOrigin=${CORS_ORIGIN}"

# Read outputs from the stack. A missing output comes back as the text None.
stack_output() {
	aws cloudformation describe-stacks --stack-name "${STACK_NAME}" \
		--query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" \
		--output text --region "${AWS_REGION_NAME}" --profile "${AWS_PROFILE_NAME}"
}
API_ENDPOINT="$(stack_output ApiEndpoint)"
REST_API_ID="$(stack_output RestApiId)"
BUCKET="$(stack_output FrontendBucketName)"
DISTRIBUTION_ID="$(stack_output FrontendDistributionId)"
COGNITO_DOMAIN="$(stack_output CognitoDomain)"
CLIENT_ID="$(stack_output UserPoolClientId)"

# Stage-only changes (authorizer, CORS) sometimes do not reach the stage.
# A new deployment each run makes sure they do.
echo "==> new API deployment on stage ${ENVIRONMENT}"
aws apigateway create-deployment --rest-api-id "${REST_API_ID}" \
	--stage-name "${ENVIRONMENT}" --region "${AWS_REGION_NAME}" --profile "${AWS_PROFILE_NAME}" \
	--description "deploy.sh $(date -u +%Y-%m-%dT%H:%M:%SZ)" >/dev/null

# Frontend. The bucket is dedicated to this stack, so sync without --delete.
# Add --delete yourself if you want removed files gone from the bucket too.
if [[ -d "${FRONTEND_DIST}" ]]; then
	echo "==> sync frontend/dist to s3://${BUCKET}/"
	aws s3 sync "${FRONTEND_DIST}" "s3://${BUCKET}/" \
		--region "${AWS_REGION_NAME}" --profile "${AWS_PROFILE_NAME}"
	# runtime config for the page: no secrets, only public endpoints and the app client id
	printf '{\n  "apiEndpoint": "%s",\n  "cognitoDomain": "%s",\n  "cognitoClientId": "%s"\n}\n' \
		"${API_ENDPOINT}" "${COGNITO_DOMAIN}" "${CLIENT_ID}" |
		aws s3 cp - "s3://${BUCKET}/config.json" \
			--content-type application/json --cache-control "no-store" \
			--region "${AWS_REGION_NAME}" --profile "${AWS_PROFILE_NAME}"
	aws s3 cp "${HERE}/config/kits.json" "s3://${BUCKET}/kits.json" \
		--content-type application/json --cache-control "public, max-age=300" \
		--region "${AWS_REGION_NAME}" --profile "${AWS_PROFILE_NAME}"
	echo "==> invalidate CloudFront distribution ${DISTRIBUTION_ID}"
	aws cloudfront create-invalidation --distribution-id "${DISTRIBUTION_ID}" \
		--paths "/*" --region "${AWS_REGION_NAME}" --profile "${AWS_PROFILE_NAME}" >/dev/null
else
	echo "skip frontend: ${FRONTEND_DIST} not found (build the frontend, then rerun)"
fi

echo "ok api ${API_ENDPOINT}"
echo "ok frontend $(stack_output FrontendUrl)"
