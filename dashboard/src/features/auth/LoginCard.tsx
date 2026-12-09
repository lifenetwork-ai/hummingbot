import { KeyRound, Loader2 } from 'lucide-react'
import type { AuthStatus } from '../../core/auth/auth-context'
import { BrandLogo } from '../../shared/components/BrandLogo'
import { Surface } from '../../shared/components/Surface'
import { AuthAlert } from './AuthAlert'
import { GoogleSignIn } from './GoogleSignIn'

export type LoginCardProps = {
  status: AuthStatus
  error: string | null
  redirect?: string
  onLogin: (credential: string) => void
}

export function LoginCard({ status, error, redirect, onLogin }: LoginCardProps) {
  return (
    <Surface className="w-full p-5 sm:p-8">
      <section className="flex w-full flex-col items-center text-center" aria-labelledby="login-title">
        <BrandLogo />
        <h1 id="login-title" className="mt-6 font-heavy text-2xl font-extrabold tracking-tight text-app-text sm:text-3xl">
          Sign in
        </h1>
        <p className="mt-2 text-xs leading-5 text-app-muted sm:text-sm sm:leading-6">
          Access is restricted to authorized operator accounts.
        </p>

        {redirect && redirect !== '/' && (
          <div className="mt-3.5 flex items-center gap-2 rounded-button border border-app-border bg-app-surface-muted px-3 py-1.5 text-xs text-app-muted">
            <KeyRound size={14} className="shrink-0 text-app-action" />
            <span>
              You will be redirected to <code className="font-mono font-medium text-app-text">{redirect}</code> after signing in.
            </span>
          </div>
        )}

        <div className="mt-6 flex flex-col items-center justify-center gap-3">
          <div className="flex w-full justify-center">
            <GoogleSignIn
              disabled={status === 'authenticating'}
              onCredential={onLogin}
            />
          </div>

          {status === 'authenticating' && (
            <div
              role="status"
              className="flex items-center gap-2.5 rounded-button border border-app-border bg-app-surface-muted px-3.5 py-2 text-sm text-app-muted"
            >
              <Loader2 className="h-4 w-4 animate-spin text-app-action" />
              <span>Verifying access…</span>
            </div>
          )}

          {error && (
            <AuthAlert
              title={error}
              description="Access is restricted to authorized operator accounts. Please contact an administrator if you need access."
              className="w-full"
            />
          )}
        </div>

      </section>
    </Surface>
  )
}
