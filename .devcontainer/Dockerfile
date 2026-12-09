FROM mcr.microsoft.com/devcontainers/python:3.11

ENV GRAMPSHOME=/home/vscode
ENV GRAMPS_VERSION=60

RUN apt-get update && apt-get install -y \
  gettext appstream pkg-config libcairo2-dev gir1.2-gtk-3.0 \
  gir1.2-gexiv2-0.10 gir1.2-osmgpsmap-1.0 poppler-utils \
  libgirepository1.0-dev libicu-dev libopencv-dev tesseract-ocr \
  tesseract-ocr-all gir1.2-pango-1.0 \
  fonts-noto-core fonts-noto-cjk \
  && rm -rf /var/lib/apt/lists/*

RUN pip install opencv-python
RUN pip install 'gramps<6.1.0'

# Install Gramps addons (FilterRules for DegreesOfSeparation filter)
RUN mkdir -p $GRAMPSHOME/gramps/gramps$GRAMPS_VERSION/plugins && \
    wget https://github.com/gramps-project/addons/archive/refs/heads/master.zip && \
    for addon in FilterRules; do \
        unzip -p master.zip addons-master/gramps$GRAMPS_VERSION/download/$addon.addon.tgz | \
        tar -xvz -C $GRAMPSHOME/gramps/gramps$GRAMPS_VERSION/plugins; \
    done && \
    rm master.zip && \
    chown -R vscode:vscode $GRAMPSHOME/gramps

# Gramps needs a writable ~/.cache/gramps, otherwise the example tree import
# fails
RUN mkdir -p /home/vscode/.cache && chown -R vscode:vscode /home/vscode/.cache

# Mount points for the persistent Claude Code / Codex volumes (see
# docker-compose.yml). Creating them here makes fresh volumes owned by vscode.
RUN mkdir -p /home/vscode/.claude /home/vscode/.codex \
  && chown vscode:vscode /home/vscode/.claude /home/vscode/.codex

USER vscode

