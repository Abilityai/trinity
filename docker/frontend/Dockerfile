FROM node:26-alpine

WORKDIR /app

# Copy package files
COPY package.json package-lock.json ./

# Install from the tracked lockfile (#4435). npm ci is lockfile-exact and fails on
# drift. A missing native binary for the container platform is fixed in
# package-lock.json, never by deleting the lockfile.
# The copy says which lockfile node_modules was installed from: Compose hands the
# node_modules volume to the next container, and scripts/ensure-deps.mjs compares.
# Keep npm's cache in the image: that install after an update takes the packages
# from it, so an update needs no registry.
RUN npm ci && cp package-lock.json node_modules/.installed-package-lock.json

# Copy application code
COPY . .

# Expose port
EXPOSE 80

# Run the development server
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0"]
