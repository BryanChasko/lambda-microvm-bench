# Reference image for a Lambda MicroVM with a persistent tmux shell.
#
# The image is arm64 (Graviton). The ttyd download below is the aarch64 binary.
# The lambda-microvms build extracts the code artifact zip, so every COPY path
# is relative to the zip root. bin/deploy-image.sh builds that zip.
#
# PID 1 is hooks_server.py. There is no init system, because the AL2023 base
# does not reach a usable multi-user.target in container mode.

ARG BASE_IMAGE=public.ecr.aws/lambda/microvms:al2023-minimal
FROM ${BASE_IMAGE}

ARG TTYD_VERSION=1.7.7
ARG CODER_UID=1000

# tmux keeps the session alive. ttyd is the fallback web terminal.
# amazon-efs-utils provides the S3 Files mount helper (mount.s3files) and the watchdog.
RUN dnf install -y tmux python3 bash curl shadow-utils amazon-efs-utils \
 && dnf clean all \
 && rm -rf /var/cache/dnf

RUN curl -fsSL -o /usr/local/bin/ttyd \
      "https://github.com/tsl0922/ttyd/releases/download/${TTYD_VERSION}/ttyd.aarch64" \
 && chmod 0755 /usr/local/bin/ttyd

# The terminal shell runs as this uid. Its home directory is shadowed by the S3 Files mount.
RUN useradd --uid "${CODER_UID}" --create-home --user-group coder

WORKDIR /opt/bench
COPY hooks_server.py /opt/bench/hooks_server.py
COPY tmux.conf /etc/tmux.conf
COPY bashrc /root/.bashrc
COPY bashrc /etc/profile.d/bench-tmux.sh
RUN chmod 0755 /opt/bench/hooks_server.py \
 && mkdir -p /opt/bench/state

# Values that do not change between deploys. S3_FILES_FS_ID is set at update time
# (see bin/deploy-image.sh), so it is not baked in here.
ENV HOOKS_PORT=9000 \
    TTYD_PORT=8080 \
    MOUNT_POINT=/home/coder \
    STATE_DIR=/opt/bench/state \
    TTYD_UID=${CODER_UID} \
    TTYD_GID=${CODER_UID}

# Informational. The platform routes these ports from the hooks configuration.
EXPOSE 9000 8080

CMD ["/usr/bin/python3", "/opt/bench/hooks_server.py"]
