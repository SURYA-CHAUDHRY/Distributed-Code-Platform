FROM eclipse-temurin:21-jdk-alpine

# Sandboxes run user code as the unprivileged `runner` user (uid 1000),
# never as root. Compilation happens in a writable tmpfs /tmp at runtime.
RUN addgroup -S runner -g 1000 \
    && adduser -S runner -u 1000 -G runner \
    && mkdir -p /workspace \
    && chown runner:runner /workspace

WORKDIR /workspace
USER runner

CMD ["sleep", "infinity"]
