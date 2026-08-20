FROM python:3.13.5-slim-bookworm

ARG ANSIBLE_CORE_VERSION=2.19.5
ARG BOTO3_VERSION=1.43.66
ARG SESSION_MANAGER_PLUGIN_VERSION=1.2.835.0

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates curl unzip \
    && curl --fail --silent --show-error --location \
      "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" \
      --output /tmp/awscliv2.zip \
    && unzip -q /tmp/awscliv2.zip -d /tmp \
    && /tmp/aws/install \
    && curl --fail --silent --show-error --location \
      "https://s3.amazonaws.com/session-manager-downloads/plugin/${SESSION_MANAGER_PLUGIN_VERSION}/ubuntu_64bit/session-manager-plugin.deb" \
      --output /tmp/session-manager-plugin.deb \
    && apt-get install --yes /tmp/session-manager-plugin.deb \
    && pip install --no-cache-dir \
      "ansible-core==${ANSIBLE_CORE_VERSION}" \
      "boto3==${BOTO3_VERSION}" \
      "botocore==${BOTO3_VERSION}" \
    && rm -rf /var/lib/apt/lists/* /tmp/aws /tmp/awscliv2.zip /tmp/session-manager-plugin.deb

COPY requirements.yml /tmp/requirements.yml
RUN ansible-galaxy collection install -r /tmp/requirements.yml

WORKDIR /runner/project/ansible
