export interface IncidentBundleBlocker {
  label: string
  detail: string
  technicalCode?: string
}

export interface IncidentBundleInput {
  generatedAt?: Date
  pageUrl?: string
  screenContext?: string
  botId?: string | null
  environment?: string | null
  exchangeAccountId?: string | null
  sessionId?: string | null
  profileId?: string | null
  marketMode?: string | null
  controlVersion?: number | null
  operationalStatus?: string | null
  blockers?: IncidentBundleBlocker[]
  reconciliation?: {
    state?: string | null
    finishedAt?: string | null
    reasons?: string[]
  } | null
  staleSignals?: string[]
  operatorNote?: string
}

/**
 * Builds a concise, standardized Markdown diagnostic summary that an Operator
 * can paste directly into Slack/Jira/Telegram for Engineering triage.
 */
export function buildIncidentBundle(input: IncidentBundleInput): string {
  const now = input.generatedAt ?? new Date()
  const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC'
  const localTime = now.toLocaleString('en-US', {
    timeZone: timezone,
    year: 'numeric',
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  })
  const pageUrl =
    input.pageUrl ?? (typeof window !== 'undefined' ? window.location.href : 'N/A')

  const lines: string[] = [
    '### LifeAI Market Making — Incident Bundle',
    `- **Captured:** ${localTime} (${timezone}) / ${now.toISOString()}`,
    `- **Page:** ${input.screenContext ? `${input.screenContext} — ` : ''}${pageUrl}`,
    `- **Bot / Env / Account:** ${input.botId ?? 'unknown'} · ${input.environment ?? 'unknown'} · ${input.exchangeAccountId ?? 'unverified'}`,
    `- **Session / Profile / Mode:** ${input.sessionId ?? 'none'} · ${input.profileId ?? '—'} · ${input.marketMode ?? '—'}`,
    `- **Control Version / Status:** ${input.controlVersion !== null && input.controlVersion !== undefined ? `v${input.controlVersion}` : '—'} · ${input.operationalStatus ?? '—'}`,
  ]

  if (input.blockers && input.blockers.length > 0) {
    lines.push('', '**Active Risk / Quoting Blockers:**')
    for (const blocker of input.blockers) {
      const code = blocker.technicalCode ? ` (\`${blocker.technicalCode}\`)` : ''
      lines.push(`- ${blocker.label}: ${blocker.detail}${code}`)
    }
  } else {
    lines.push('', '**Active Risk / Quoting Blockers:** None reported')
  }

  if (input.reconciliation) {
    const recState = input.reconciliation.state ?? 'unknown'
    const recTime = input.reconciliation.finishedAt ?? 'never'
    const recReasons =
      input.reconciliation.reasons && input.reconciliation.reasons.length > 0
        ? ` · reasons: \`${input.reconciliation.reasons.join(', ')}\``
        : ''
    lines.push(
      '',
      `**Exchange Reconciliation:** \`${recState}\` (last finished: ${recTime}${recReasons})`,
    )
  }

  if (input.staleSignals && input.staleSignals.length > 0) {
    lines.push('', '**Stale / Unverified Data Signals:**')
    for (const signal of input.staleSignals) {
      lines.push(`- ${signal}`)
    }
  }

  if (input.operatorNote) {
    lines.push('', `**Requested Action / Context:** ${input.operatorNote}`)
  }

  return lines.join('\n')
}
