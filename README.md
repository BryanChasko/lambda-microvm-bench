# lambda-microvm-bench

<p align="center"><strong><a href="https://builder.aws.com/content/3NDipZv1U5SjNUIFshU1zyncnon/digital-workbench-on-aws">Read the article: Digital Workbench on AWS</a></strong></p>

A reference build of a browser terminal on [AWS Lambda MicroVMs](https://docs.aws.amazon.com/lambda/): sign in, pick a kit, and a persistent Linux shell opens in the tab. The shell lives in tmux on an AWS Graviton microVM running Amazon Linux 2023, your home directory lives on Amazon S3 Files, and the microVM suspends when you walk away.

These files are simplified reference versions of the bench described in the AWS Builder Center article [Digital Workbench on AWS](https://builder.aws.com/content/3NDipZv1U5SjNUIFshU1zyncnon/digital-workbench-on-aws). They are meant to be read and adapted, not run unchanged in production. The design starts from Eric Johnson's [Lambda MicroVMs + S3 Files: My Claude Code Sandbox for iPad](https://builder.aws.com/content/3GVsxjSvKoea0svyMz3YfqFc2P1/lambda-microvms-s3-files-my-claude-code-sandbox-for-ipad) and [Baking a Fast Lambda MicroVM](https://builder.aws.com/content/3GVu6Qlb6CYBvs71vShrLHGyTKZ/baking-a-fast-lambda-microvm-lessons-learned-in-the-trenches). Once the terminal is up, the [browser terminal cheat sheet](https://bryanchasko.com/tools/browser-terminal-cheatsheet/) covers the keys.

## How a session runs

```
browser (xterm.js) --HTTPS--> Amazon CloudFront --> S3 bucket (static page, config.json, kits.json)
       |
       |--HTTPS + Cognito id token--> Amazon API Gateway --> authorizer Lambda (token + allow-list)
       |                                                 --> token Lambda --> Amazon DynamoDB (sessions)
       |                                                        |
       |                                                        +--> run_microvm / resume_microvm
       |                                                        +--> create_microvm_shell_auth_token (55 min)
       |
       +--WebSocket, token in Sec-WebSocket-Protocol--> SHELL_INGRESS --> raw PTY in the microVM
                                                                          /root/.bashrc --> tmux "bench"
                                                                          /home/coder  <-- Amazon S3 Files
```

1. The page signs in with the Amazon Cognito hosted UI (authorization code with PKCE, no client secret).
2. Launch sends `POST /session/start` with a kit slug. The token Lambda calls `run_microvm` with the image ARN, a run-hook payload (file system id, the user's access point ARN, the project slug) and the `SHELL_INGRESS` network connector.
3. The token Lambda mints a 55 minute shell token with `create_microvm_shell_auth_token` and returns it with the microVM endpoint.
4. The page opens a WebSocket with the protocols `lambda-microvms` and `lambda-microvms.authentication.<token>`. A browser WebSocket cannot set headers, so the subprotocol is the only place the credential can go without a query string.
5. Inside the microVM, `hooks_server.py` (PID 1) has already mounted S3 Files at `/home/coder` in the run hook. The ingress shell reads `/root/.bashrc`, which attaches tmux.
6. An open tab sends `PATCH /sessions/<id>` with `lastActiveAt` once a minute. After the idle timeout the microVM suspends; the next `POST /session/start` with the session id resumes it, and tmux is still there.

## What is in the repo

| path                                                           | what it does                                                                                                                                                                                                                                                                                              |
| -------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [`frontend/`](frontend/)                                       | the page: TypeScript built with bun into `frontend/dist`. [`src/terminal.ts`](frontend/src/terminal.ts) holds the xterm.js setup, the WebSocket and reconnect logic; [`src/auth.ts`](frontend/src/auth.ts) the Cognito PKCE sign-in. [`frontend/README.md`](frontend/README.md) explains the render path. |
| [`token_lambda/handler.py`](token_lambda/handler.py)           | launch, resume, reuse, terminate, heartbeat, token minting and the DynamoDB session table                                                                                                                                                                                                                 |
| [`authorizer_lambda/handler.py`](authorizer_lambda/handler.py) | verifies the Cognito id token (RS256 against the user pool JWKS, stdlib only) and checks the group and the allow-listed `sub`                                                                                                                                                                             |
| [`image/Dockerfile`](image/Dockerfile)                         | the microVM image: Amazon Linux 2023 arm64, tmux, ttyd, the S3 Files mount helper                                                                                                                                                                                                                         |
| [`image/hooks_server.py`](image/hooks_server.py)               | PID 1: answers the lifecycle hooks on port 9000, mounts S3 Files in the run hook, walks the cold path in `/validate`, starts ttyd on 8080 as a fallback, reaps children                                                                                                                                   |
| [`image/bashrc`](image/bashrc)                                 | attaches tmux and never `exec`s it, so a dropped WebSocket kills only the tmux client                                                                                                                                                                                                                     |
| [`image/tmux.conf`](image/tmux.conf)                           | prefix Ctrl+A, mouse on, 50,000 lines of history                                                                                                                                                                                                                                                          |
| [`bin/deploy-image.sh`](bin/deploy-image.sh)                   | packages the image files and creates the image on the first run, updates it after; sends `--additional-os-capabilities '["ALL"]'` every time                                                                                                                                                              |
| [`template.yaml`](template.yaml)                               | AWS SAM: VPC with a NAT instance, S3 Files, Cognito, API Gateway, both Lambdas, DynamoDB, the frontend bucket and CloudFront, the image build role and artifact bucket                                                                                                                                    |
| [`deploy.sh`](deploy.sh)                                       | `sam build` and `sam deploy`, then uploads the page, `config.json` and `kits.json` and invalidates CloudFront                                                                                                                                                                                             |
| [`config/kits.json`](config/kits.json)                         | the kits the page offers: slug, name, working directory                                                                                                                                                                                                                                                   |

## Costs, and the cheap choices

Compute bills only while a microVM runs. What bills all month is what stays: the NAT instance, the S3 Files home, the session table. A month with a few sessions comes to a few dollars, most of it the NAT instance.

| piece                              | choice here                                          | why it is cheap                                                                                                                               |
| ---------------------------------- | ---------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| outbound internet for the microVMs | one `t4g.nano` NAT instance, public IPv4             | about $0.0042 an hour plus $0.005 for the IPv4 address. A managed NAT gateway starts near $0.045 an hour before data, roughly five times more |
| frontend                           | static files built with bun, in S3 behind CloudFront | no server; the CloudFront free tier covers one person                                                                                         |
| sign-in                            | Amazon Cognito, admin-create-user only               | free up to 10,000 monthly active users, and nobody can sign themselves up                                                                     |
| sessions                           | DynamoDB on demand with a TTL                        | pennies at one user's request volume                                                                                                          |
| home directory                     | Amazon S3 Files                                      | you pay for what you store, not for an always-on disk                                                                                         |
| compute                            | AWS Lambda MicroVM, 1 vCPU, 2 GiB, idle suspend      | nothing while suspended or terminated                                                                                                         |

If your agents do not need the internet, drop the NAT instance and add VPC endpoints for the AWS services they call. Check current prices for your region on the AWS pricing pages before you deploy.

## Deploy

You need an AWS account in a region where Lambda MicroVMs are available, the AWS CLI v2 with the `lambda-microvms` commands, the AWS SAM CLI, [bun](https://bun.sh), and Python 3.12.

```bash
export AWS_PROFILE_NAME=your-profile AWS_REGION_NAME=us-west-2
export COGNITO_DOMAIN_PREFIX=bench-yourname   # must be unique in the region

# 1. build the page
(cd frontend && bun install && bun run build)

# 2. first deploy: no image yet, nobody allowed yet
ALLOWED_SUBS=none ./deploy.sh

# 3. build the image. it needs this stack's S3 Files file system id
out() { aws cloudformation describe-stacks --stack-name bench-ref-dev \
  --query "Stacks[0].Outputs[?OutputKey=='$1'].OutputValue" --output text \
  --region "$AWS_REGION_NAME" --profile "$AWS_PROFILE_NAME"; }
REGION=$AWS_REGION_NAME ARTIFACT_BUCKET=$(out ArtifactBucketName) \
BUILD_ROLE_ARN=$(out ImageBuildRoleArn) S3_FILES_FS_ID=$(out WorkspaceFileSystemId) \
  ./bin/deploy-image.sh "first build"

# 4. create your user and put it in the access group
POOL=$(out UserPoolId)
# no email is sent; the hosted sign-in page asks for a new password on first sign-in.
# read the temporary password from the terminal so it stays out of shell history.
read -rsp "temporary password: " TEMP_PW && echo
aws cognito-idp admin-create-user --user-pool-id "$POOL" --username you \
  --temporary-password "$TEMP_PW" --message-action SUPPRESS \
  --region "$AWS_REGION_NAME" --profile "$AWS_PROFILE_NAME"
unset TEMP_PW
aws cognito-idp admin-add-user-to-group --user-pool-id "$POOL" --username you \
  --group-name bench-access --region "$AWS_REGION_NAME" --profile "$AWS_PROFILE_NAME"
SUB=$(aws cognito-idp admin-get-user --user-pool-id "$POOL" --username you \
  --query "UserAttributes[?Name=='sub'].Value" --output text \
  --region "$AWS_REGION_NAME" --profile "$AWS_PROFILE_NAME")

# 5. second deploy with the image and your sub
IMAGE_ARN=arn:aws:lambda:$AWS_REGION_NAME:<account-id>:microvm-image:lmb-bench-image \
ALLOWED_SUBS=$SUB ./deploy.sh

# 6. open the page
echo "$(out FrontendUrl)"
```

`deploy-image.sh` prints the image ARN; use it in step 5. After that, change the image files and rerun step 3, change the page and rerun steps 1 and 5.

To tear it all down, empty the frontend and artifact buckets, then `sam delete --stack-name bench-ref-dev`. Terminate any running microVMs first. The NAT instance stops billing with the stack.

## The terminal in the browser

The page uses [xterm.js](https://xtermjs.org/) 5 with three addons, bundled by bun from npm:

- `@xterm/addon-fit` sizes the grid of rows and columns to the container. The page calls `fit()` once after opening, on window resize, and from a `ResizeObserver` on the container, so layout shifts redraw too.
- `@xterm/addon-web-links` makes URLs in the output clickable.
- `@xterm/addon-webgl` draws the cells on the GPU, six to nine times faster than the canvas renderer. When the browser drops the GPU context, the addon disposes itself and xterm.js keeps drawing with its DOM renderer.

Order matters: the page waits on `document.fonts.ready` before `term.open()`. xterm.js measures one character cell to size the grid and builds the WebGL glyph atlas from it, so opening before the webfont arrives lays the grid out in the fallback font.

Keystrokes go out through `term.onData` as bytes on the WebSocket, and PTY output comes back as binary or text frames into `term.write`. When the grid size changes, `term.onResize` sends `{"type":"resize","cols":..,"rows":..}`, and the PTY applies it as a window-size change so tmux and full-screen programs redraw. If the socket drops, the page retries after five seconds and shows a banner while it does. The xterm clipboard addon is left out on purpose: it intercepts OSC 52 and fights manual paste handlers.

[`frontend/README.md`](frontend/README.md) covers the render path, the config shape and the bun build in more detail.

## tmux

The ingress shell is a non-login root shell, so it reads only `/root/.bashrc`. [`image/bashrc`](image/bashrc) runs `tmux new-session -A -s bench` and then `exit 0`. It does not `exec` tmux: an `exec` would replace the shell, so a dropped WebSocket would kill it and the page would show `[exited]`. With the parent shell kept, a disconnect kills only the tmux client, and the next connection attaches to the same `bench` session. Set `BENCH_NO_TMUX=1` to get a plain shell.

[`image/tmux.conf`](image/tmux.conf) moves the prefix to Ctrl+A, turns the mouse on, and keeps 50,000 lines of history. The full bench page uses Ctrl+B for a sidebar toggle; this reference page has no sidebar, so put the prefix back on Ctrl+B if you prefer it.

## Caveats

- The Lambda MicroVM API names here follow the version these files were written against. Check them against the current AWS documentation and CLI help.
- The python3.12 Lambda runtime may ship a boto3 without the `lambda-microvms` client. If so, package a newer boto3 with the token Lambda.
- The image's `CAP_SYS_ADMIN` capability, needed for the S3 Files mount, must be set when the image is created. `deploy-image.sh` sends it on every call so an update cannot drop it.
- None of this has been load tested. It is written for one or a few people.

## The article

The story behind this build, with its figures and costs, is on AWS Builder Center: [Digital Workbench on AWS](https://builder.aws.com/content/3NDipZv1U5SjNUIFshU1zyncnon/digital-workbench-on-aws). Comments and questions are welcome there.

## License

MIT. See [LICENSE](LICENSE).
