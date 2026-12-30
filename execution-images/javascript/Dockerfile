FROM node:20-alpine

# `node` is the unprivileged user shipped with the base image (uid 1000);
# user code never runs as root.
USER node
WORKDIR /home/node

CMD ["node", "-"]
