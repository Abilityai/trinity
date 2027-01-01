import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import path from 'path'

// Use localhost for local dev, backend for Docker
const backendHost = process.env.DOCKER_ENV ? 'backend' : 'localhost'

// Issue #549: dev-mode security headers. Production nginx adds these via
// security-headers.conf; without this plugin, `npm run dev` serves HTML
// without any security headers and devs miss CSP-violation regressions
// until prod. Mirrors security-headers.conf as closely as Vite's
// JS-runtime-emitted asset model allows. HSTS is intentionally NOT set
// here — dev runs over HTTP and HSTS would force the dev box's hostname
// to HTTPS in the browser HSTS cache, breaking any subsequent HTTP work
// on the same port.
const devSecurityHeaders = {
  'X-Frame-Options': 'SAMEORIGIN',
  'X-Content-Type-Options': 'nosniff',
  'X-XSS-Protection': '0',
  'Referrer-Policy': 'strict-origin-when-cross-origin',
  'Permissions-Policy': 'camera=(), microphone=(self), geolocation=(), payment=()',
  'Cross-Origin-Opener-Policy': 'same-origin',
  'Cross-Origin-Resource-Policy': 'same-origin',
  // script-src is the production one ('self' only). `start.sh` without
  // --hosted serves the UI from this dev server, so this is the policy the
  // browser enforces on that install. Vite 8 loads its HMR client and the app
  // as same-origin module scripts with no inline script and no eval, so hot
  // reload and the error overlay need nothing more. Do not widen it for a dev
  // tool: what fails here fails in production too.
  // Guard: tests/unit/devServerHeaders.spec.js.
  //
  // blob: note (#1400): connect-src, media-src, object-src and frame-src MUST
  // include blob: so the Files-tab preview/download can fetch(URL.createObjectURL
  // (blob)) and render blob: URLs via <img>/<video>/<audio> and PDF <embed>. The
  // PDF <embed> needs BOTH object-src (element) and frame-src (Chrome renders the
  // embedded PDF in an internal viewer frame). Keep in sync with the mirrored
  // production CSP in security-headers.conf.
  'Content-Security-Policy':
    "default-src 'self'; " +
    "script-src 'self'; " +
    "style-src 'self' 'unsafe-inline'; " +
    "img-src 'self' data: blob: https:; " +
    "media-src 'self' blob:; " +
    "font-src 'self'; " +
    "connect-src 'self' blob: ws: wss: https://us-central1-mcp-server-project-455215.cloudfunctions.net https://intake.abilityai.dev https://api.sandbox.nevermined.app https://api.live.nevermined.app; " +
    "object-src 'self' blob:; " +
    "frame-src 'self' blob: https://embed.nevermined.app; " +
    "frame-ancestors 'self'; " +
    "base-uri 'self'; " +
    "form-action 'self'",
}

const securityHeadersPlugin = {
  name: 'trinity-security-headers',
  configureServer(server) {
    server.middlewares.use((req, res, next) => {
      for (const [name, value] of Object.entries(devSecurityHeaders)) {
        res.setHeader(name, value)
      }
      next()
    })
  },
}

export default defineConfig({
  plugins: [vue(), securityHeadersPlugin],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  // #2705: pre-bundle every package a dynamic `import('…')` names. Vite's dependency
  // scanner tree-shakes each script block before it records imports, so a dynamic
  // bare import inside an unexported helper (CanvasDiagram.vue's `ensureMermaid()`,
  // in a plain <script> block only <script setup> calls) is never discovered at
  // startup. The first served page that includes the file then re-optimises and
  // full-reloads every open tab — every developer's, and every Playwright page
  // mid-run. Static imports are always found; only dynamic ones can be missed, and
  // whether one is found depends on how its caller happens to be wired, so the rule
  // lists them all. Guard: tests/unit/optimizeDepsIncludeGuard.spec.js.
  optimizeDeps: {
    include: ['mermaid', 'qrcode', '@nevermined-io/ui-widgets'],
  },
  server: {
    port: 80,
    // Allow all hosts - Trinity runs behind a reverse proxy that handles host validation
    allowedHosts: true,
    proxy: {
      // Trailing slash matters: `/api` (no slash) is a prefix that captures
      // the SPA route `/api-keys` and forwards it to the backend → 404. Use
      // `/api/` so only proper API paths are proxied.
      //
      // changeOrigin:false keeps the browser's Host (#4476), as prod nginx does
      // with `Host $host`. The backend builds the URLs it hands back from that
      // Host — the advertised MCP URL, a schedule's webhook URL — so with the
      // Host rewritten they named the container (`http://backend:8080/mcp`).
      // No X-Forwarded-* here: with X-Forwarded-Proto the backend advertises
      // `<origin>/mcp`, and this dev server does not proxy /mcp.
      // Guard: tests/unit/viteApiProxyHost.spec.js.
      '/api/': {
        target: `http://${backendHost}:8000`,
        changeOrigin: false,
        ws: true,
      },
      '/token': {
        target: `http://${backendHost}:8000`,
        changeOrigin: true,
      },
      // A2A inbound server (trinity-enterprise#157): the public well-known card
      // + JSON-RPC/SSE task endpoint live on the backend under /a2a/. Proxy it
      // (mirrors the prod nginx block) so the card URL resolves on the dev origin.
      // changeOrigin:false preserves the browser Host so the backend renders the
      // card's `url` against the real front-door origin (dev has no PUBLIC_CHAT_URL);
      // prod nginx uses `Host $host` for the same reason.
      '/a2a/': {
        target: `http://${backendHost}:8000`,
        changeOrigin: false,
        // Overwrite X-Real-IP from the socket, as prod nginx does with
        // $remote_addr (#181). Belt-and-braces since trinity-enterprise#873: the
        // backend keys rate limits on the address utils/client_ip.py resolves,
        // which never reads X-Real-IP and treats this proxy as a plain peer.
        configure: (proxy) => {
          proxy.on('proxyReq', (proxyReq, req) => {
            proxyReq.setHeader('X-Real-IP', req.socket.remoteAddress || '')
          })
        },
      },
      '/ws': {
        target: `ws://${backendHost}:8000`,
        ws: true,
      },
    }
  }
})
