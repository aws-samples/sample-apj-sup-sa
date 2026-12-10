# postgres:<PG_MAJOR> with PL/Python and the decider extension installed.
# Derived from pg-jev (https://github.com/realZachi/pg-jev), Copyright (c) 2026, Zachi,
# under the PostgreSQL License. See THIRD-PARTY-LICENSES.
#   docker build -t pg-decider .
#   export PGPASSWORD="$(openssl rand -hex 16)"
#   docker run -d -p 127.0.0.1:5432:5432 -e POSTGRES_PASSWORD="$PGPASSWORD" pg-decider
#   psql -h 127.0.0.1 -U postgres -c "CREATE EXTENSION decider CASCADE"
# Publish on 127.0.0.1 only: a bare -p 5432:5432 listens on every interface, with a superuser.
ARG PG_MAJOR=16
FROM public.ecr.aws/docker/library/postgres:${PG_MAJOR}
ARG PG_MAJOR
RUN apt-get update \
 && apt-get install -y --no-install-recommends postgresql-plpython3-${PG_MAJOR} ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY decider.control /usr/share/postgresql/${PG_MAJOR}/extension/
COPY sql/decider--*.sql /usr/share/postgresql/${PG_MAJOR}/extension/
USER postgres
HEALTHCHECK --interval=10s --timeout=5s --start-period=30s --retries=3 \
  CMD pg_isready -U postgres || exit 1
