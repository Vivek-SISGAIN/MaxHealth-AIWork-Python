# Dockerfile - Python 3.12 with system deps and Microsoft ODBC Driver 17
FROM python:3.12-slim

# set workdir
WORKDIR /app

# Install system packages needed for building wheels, image/pdf libs, and ODBC
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    gnupg \
    apt-transport-https \
    build-essential \
    gcc \
    g++ \
    libpq-dev \
    unixodbc-dev \
    unixodbc \
    wget \
    git \
    poppler-utils \
    libjpeg-dev \
    zlib1g-dev \
    libfreetype6-dev \
    liblcms2-dev \
    libopenblas-dev \
    pkg-config \
 && rm -rf /var/lib/apt/lists/*

# Add Microsoft package signing key and repository (Ubuntu 22.04 config)
# NOTE: change '22.04' below if you have a specific reason to use another distro version.
RUN curl -fsSL https://packages.microsoft.com/keys/microsoft.asc | gpg --dearmor > /etc/apt/trusted.gpg.d/microsoft.gpg \
 && curl -fsSL https://packages.microsoft.com/config/ubuntu/22.04/prod.list > /etc/apt/sources.list.d/mssql-release.list \
 && apt-get update \
 && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql17 \
 && rm -rf /var/lib/apt/lists/*

# Upgrade pip, setuptools, wheel
RUN python -m pip install --upgrade pip setuptools wheel

# Copy and install python deps
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . /app

# create a non-root user to run the app
RUN useradd --create-home appuser && chown -R appuser:appuser /app
USER appuser

# Expose port
EXPOSE 8000

# Default command for development (reload). For production override command in compose or use gunicorn/uvicorn workers.
# CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--reload", "--timeout-keep-alive", "800"]
