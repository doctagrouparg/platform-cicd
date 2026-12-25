# An application for the tests: a variable of the build decides how it behaves.
# busybox:1.37
FROM busybox@sha256:5b0da975d434fb4475a57a353c505122dffbe8b066b7414a3a4391e20bc41028
ARG NEXT_PUBLIC_VERSION
ARG NEXT_PUBLIC_BEHAVIOR=healthy
RUN test "$NEXT_PUBLIC_BEHAVIOR" != does-not-compile \
  && echo "$NEXT_PUBLIC_VERSION" > /version && echo "$NEXT_PUBLIC_BEHAVIOR" > /behavior && mkdir -m 777 /www
COPY app.sh /
USER 1000
ARG APP_VERSION
ENV APP_VERSION=$APP_VERSION
ENTRYPOINT ["/app.sh"]
