/**
 * Which git host an agent's repository is on, and what to call it.
 *
 * The backend answers this with a `provider` field (`github` | `gitlab`) on
 * the git status / config / bind responses and `git_provider` on the fleet
 * payload — decided by the same rule the API traffic follows
 * (`git_host_settings.provider_for_base`), so a self-hosted GitLab on any
 * hostname is recognised. A response from an older backend carries no field;
 * then the remote URL's host is the hint (`gitlab.com` / `gitlab.*`), and
 * GitHub, the historical default, is the fallback.
 */
export const GIT_PROVIDERS = Object.freeze({ github: 'GitHub', gitlab: 'GitLab' })

function hostOf(remoteUrl) {
  const raw = typeof remoteUrl === 'string' ? remoteUrl.trim() : ''
  if (!raw) return ''
  const scp = raw.match(/^[\w.-]+@([\w.-]+):(?!\/)/)
  if (scp) return scp[1].toLowerCase()
  try {
    return new URL(raw).hostname.toLowerCase()
  } catch {
    return ''
  }
}

export function resolveGitProvider({ provider, remoteUrl } = {}) {
  const explicit = typeof provider === 'string' ? provider.toLowerCase() : ''
  if (explicit in GIT_PROVIDERS) return explicit
  const host = hostOf(remoteUrl)
  if (host === 'gitlab.com' || host.startsWith('gitlab.')) return 'gitlab'
  return 'github'
}

export function gitProviderLabel(provider) {
  return GIT_PROVIDERS[resolveGitProvider({ provider })]
}
