# TODO

* valkeyConnection.password: changeme
* valkey.auth.aclUsers.default.password: changeme
* Note in values.yaml: # Note: no-new-privileges is set via container's security-opt annotation below

## Summary of Changes

1. Dynamic env vars helper (_helpers.tpl):
- Added rutineret.env template helper for generating env vars from values.yaml
2. Separate volume configs (values.yaml):
- Added volumeMounts: [] to both api and worker sections
3. Enhanced security (values.yaml):
- Added seccompProfile and seLinuxOptions to securityContext
- Added pod annotations for security profiles in all deployment templates
4. Tmpfs support (all deployment templates):
- Added tmpfs volumes (/tmp) with 1Gi memory limit to api, worker, and beat deployments
- Added volumeMounts for tmpfs in all containers
5. Dynamic env configmap (new configmap-env.yaml):
- Created new template that generates a ConfigMap from .Values.env
- Updated all deployments to reference this configmap
  Note: The health check in rutineret's docker-compose was already present, so no change was needed there.


# Rutineret Django API

Django REST API with JWT authentication and role-based access control.

## Quick Start

```bash
# Install uv
curl -LsSf https://astral.sh/uv/install.sh | sh

# Setup and run
uv venv
uv sync
uv run manage.py migrate
uv run manage.py setup_initial_data
uv run poe dev  # Start development server
```

## Available Scripts

- `uv run poe dev` - Start development server
- `uv run poe test` - Run tests with coverage
- `uv run poe test-verbose` - Run tests with detailed output and HTML coverage
- `uv run poe migrate` - Run database migrations
- `uv run poe setup` - Run initial data setup
- `uv run poe shell` - Django shell
- `uv run poe shell-plus` - Django shell_plus (if django-extensions is installed)
- `uv run poe reset-db` - Reset database (destructive)
- `uv run poe collectstatic` - Collect static files
- `uv run poe createsuperuser` - Create superuser
- `uv run poe makemigrations` - Create migrations
- `uv run poe check` - Run ruff linter
- `uv run poe format` - Format code with ruff
- `uv run poe fix` - Fix code with ruff
- `uv run poe lint` - Run both linting and format checking

## Features

- JWT Authentication with access/refresh tokens
- Role-based access control with JSON permissions
- User profiles with avatars and extended fields
- OpenAPI/Swagger documentation
- CORS support for frontend integration
- Comprehensive testing suite

## API Documentation

Once running, visit:
- Swagger UI: `http://localhost:8000/api/docs/`
- ReDoc: `http://localhost:8000/api/redoc/`

## Development

This project uses:
- **Python 3.14+**
- **Django 5.2.10**
- **uv** for dependency management
- **pytest** for testing
- **ruff** for linting and formatting