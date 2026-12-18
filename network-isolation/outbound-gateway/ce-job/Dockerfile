FROM registry.access.redhat.com/ubi10/nodejs-24-minimal:latest

WORKDIR /job

# The job has no dependencies besides the Node.js runtime
COPY --chown=1001:0 job.mjs .

USER 1001

CMD ["node", "job.mjs"]
