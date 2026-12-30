FROM gcc:14-bookworm

# Sandboxes run user code as the unprivileged `runner` user (uid 1000),
# never as root. Compilation happens in a writable tmpfs /tmp at runtime.
RUN groupadd -g 1000 runner \
    && useradd -m -u 1000 -g runner runner \
    && mkdir -p /workspace \
    && chown runner:runner /workspace

WORKDIR /workspace
USER runner

CMD ["sleep", "infinity"]
