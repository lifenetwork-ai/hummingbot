/** Generated from docs/api/openapi.json. Run pnpm run api:generate; do not edit. */
export interface paths {
    "/api/v1/admin/access/accounts": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List approved accounts and roles */
        get: operations["listAdminAccounts"];
        put?: never;
        /** Approve one Google account and assign its role */
        post: operations["addAdminAccount"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/access/accounts/{account_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Change an approved account role or disable its access */
        post: operations["changeAdminAccount"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/access/bootstrap": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Check readiness before disabling bootstrap password sign-in */
        get: operations["getAdminBootstrap"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/access/login": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Sign in with verified Google identity or enabled bootstrap password */
        post: operations["adminLogin"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/access/me": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read your current role and permissions */
        get: operations["getAdminIdentity"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/audit": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read security history: who changed access or connections and when */
        get: operations["getAdminAudit"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/balances": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read account cash and equity once, with observation freshness */
        get: operations["getBalances"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/balances/changes": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Compare observed account cash by asset and period */
        get: operations["getBalanceChanges"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/commands": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Find previous session-control receipts after reload or operator handover */
        get: operations["listCommands"];
        put?: never;
        /** Accept an idempotent start, switch or stop */
        post: operations["submitCommand"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/commands/{command_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read accepted, applying or final command outcome */
        get: operations["getCommand"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/credentials": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read deployment-enabled connection inputs; saved secrets are never returned */
        get: operations["listCredentialInputs"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/credentials/operations/{operation_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read durable connection operation progress and its confirmed outcome */
        get: operations["getCredentialOperation"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/credentials/operations/{operation_id}/retry": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Resume the same blocked cleanup; never starts trading or skips unknown orders */
        post: operations["retryCredentialCleanup"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/credentials/{exchange}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read saved versus loaded connection state without revealing credentials */
        get: operations["getExchangeCredentialStatus"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/credentials/{exchange}/{connector}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Validate and save a full connection after acknowledged Stop; never resumes trading */
        post: operations["setExchangeCredentials"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/credentials/{exchange}/{connector}/cleanup-credentials": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Replace an existing same-account key only to resume blocked cleanup */
        post: operations["repairCleanupCredentials"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/credentials/{exchange}/{connector}/revoke": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Stop trading, cancel bot orders, close managed perpetual positions, then remove this saved key */
        post: operations["disconnectExchangeCredentials"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/diagnostics/submissions": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Admin only. Read volatile Demo timing batches. Use cursor=tail to begin sampling. */
        get: operations["getSubmissionTimings"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/docs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Open the protected interactive API documentation */
        get: operations["getSwaggerUI"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/docs/assets/{asset}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read bundled Swagger UI assets */
        get: operations["getSwaggerAsset"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/fills": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read bounded fills, original fees and conversion coverage */
        get: operations["listFills"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/openapi.json": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read the generated API contract */
        get: operations["getOpenAPI"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/orders": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read bounded bot-owned order history */
        get: operations["listOrders"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/orders/{order_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read one recorded order and its bounded status timeline */
        get: operations["getOrder"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/performance": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read separate cached V2 controller performance; daily recorded fees/funding are linked */
        get: operations["getPerformance"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/positions": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read last observed actual perpetual exposure, including after stop */
        get: operations["getPositions"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/profiles": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read deployed MM defaults and limits */
        get: operations["listProfiles"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/reconciliation": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read the latest stored check outcome without contacting OKX */
        get: operations["getReconciliation"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/reconciliation/check": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Request one bounded observational check; does not repair or control trading */
        post: operations["requestReconciliation"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/reconciliation/{check_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read the requested check even after a newer check starts */
        get: operations["getReconciliationById"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/recovery": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read recovery blockers and the latest reviewed operation */
        get: operations["getRecovery"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/recovery/check": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Check stopped history and preview verified repairs; does not clear HALT */
        post: operations["checkRecovery"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/recovery/operations/{operation_id}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read exact recovery progress or outcome without contacting the exchange */
        get: operations["getRecoveryOperation"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/recovery/reset": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Revalidate and apply the reviewed technical recovery; leaves trading stopped */
        post: operations["resetRecovery"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/reference-pairs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Search supported OKX spot USDT references, including pairs outside YAML */
        get: operations["listReferencePairs"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/risk/drawdown": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read the Demo drawdown re-arm prerequisites and latest review */
        get: operations["getDrawdownRearm"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/risk/drawdown/check": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Verify stopped Demo ledger, exchange exposure and current drawdown */
        post: operations["checkDrawdownRearm"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/risk/drawdown/rearm": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Recheck drawdown, re-arm the existing limits and leave Demo stopped */
        post: operations["confirmDrawdownRearm"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/risk/spot-outflow": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Review a Spot BUY limit change while stopped */
        get: operations["reviewSpotOutflowLimit"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/risk/spot-outflow/confirm": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Adopt the reviewed Spot limit and remain stopped */
        post: operations["confirmSpotOutflowLimit"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/sessions": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Find recorded sessions; legacy sessions without creation history may be absent */
        get: operations["listSessions"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/sessions/{session_id}/configuration": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read pinned session configuration; restart never replaces it with current YAML */
        get: operations["getSessionConfiguration"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/sessions/{session_id}/events": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read recorded session transitions and original configuration */
        get: operations["getSessionEvents"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/statistics/daily": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read market-day statistics with explicitly stale last-good fallback on transient refresh failure */
        get: operations["getDailyStatistics"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/statistics/liquidity": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read sampled own-quote coverage without exchange requests */
        get: operations["getLiquidity"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/v1/admin/status": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Read requested and observed bot state */
        get: operations["getRuntimeStatus"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
}
export type webhooks = Record<string, never>;
export interface components {
    schemas: {
        /** AccountBalances */
        AccountBalancesOutput: {
            /** Account Id */
            account_id: string | null;
            /** Balances */
            balances: components["schemas"]["BalanceObservationOutput"][];
            /** Environment */
            environment: string;
            /** Identity Verified */
            identity_verified: boolean;
        };
        /** AccountResponse */
        AccountResponseOutput: {
            /** Active */
            active: boolean;
            /** Bound */
            bound: boolean;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Email */
            email: string;
            /** Id */
            id: string;
            /**
             * Role
             * @enum {string}
             */
            role: "admin" | "write" | "read";
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
            /** Version */
            version: number;
        };
        /** AccountsPage */
        AccountsPageOutput: {
            /** Items */
            items: components["schemas"]["AccountResponseOutput"][];
            /** Next Cursor */
            next_cursor: string | null;
        };
        /** ActionAvailability */
        ActionAvailabilityOutput: {
            /** Allowed */
            allowed: boolean;
            /** Detail */
            detail: string;
            /**
             * Reason Code
             * @default null
             */
            reason_code: string | null;
        };
        /** AddAccountRequest */
        AddAccountRequest: {
            /**
             * Active
             * @default true
             */
            active: boolean;
            /** Email */
            email: string;
            /**
             * Role
             * @enum {string}
             */
            role: "admin" | "write" | "read";
        };
        /** AuditEventResponse */
        AuditEventResponseOutput: {
            /** Action */
            action: string;
            /** Actor Email */
            actor_email: string | null;
            /** Actor Id */
            actor_id: string | null;
            /** Actor Kind */
            actor_kind: string;
            /** Actor Role */
            actor_role: string | null;
            /** Connector */
            connector: string | null;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Details */
            details: {
                [key: string]: unknown;
            };
            /** Environment */
            environment: string | null;
            /** Exchange */
            exchange: string | null;
            /** Id */
            id: string;
            /** Operation Id */
            operation_id: string | null;
            /** Outcome */
            outcome: string;
            /** Reason Code */
            reason_code: string | null;
            /** Request Id */
            request_id: string;
            /** Target Id */
            target_id: string | null;
        };
        /** AuditPage */
        AuditPageOutput: {
            /** Items */
            items: components["schemas"]["AuditEventResponseOutput"][];
            /** Next Cursor */
            next_cursor: string | null;
        };
        /** AutomaticRecoveryStatus */
        AutomaticRecoveryStatusOutput: {
            /**
             * Admission Mode
             * @default paused
             * @enum {string}
             */
            admission_mode: "paused" | "funded_spot_sell";
            /**
             * Cold Recovery Supported
             * @default false
             */
            cold_recovery_supported: boolean;
            /**
             * Isolated
             * @default false
             */
            isolated: boolean;
            /**
             * Last Progress At
             * @default null
             */
            last_progress_at: number | null;
            /**
             * Next Retry At
             * @default null
             */
            next_retry_at: number | null;
            /**
             * Operator Required
             * @default false
             */
            operator_required: boolean;
            /**
             * Order Id
             * @default null
             */
            order_id: string | null;
            /**
             * Order Ids
             * @description Complete isolated order scope when available.
             */
            order_ids?: string[];
            /**
             * Phase
             * @enum {string}
             */
            phase: "idle" | "reconciling" | "bootstrapping_recovery" | "waiting_for_readiness" | "settled_stopped" | "manual_required";
            /**
             * Quarantined Orders
             * @default 0
             */
            quarantined_orders: number;
            /**
             * Reason Code
             * @default null
             */
            reason_code: string | null;
            /** Reserved Base */
            reserved_base?: {
                [key: string]: string;
            };
            /**
             * Reserved Quote Worst Case
             * @default 0
             */
            reserved_quote_worst_case: string;
            /**
             * Retry Count
             * @description Recovery retries scheduled during this incident.
             */
            retry_count?: number;
            /**
             * Stale
             * @default false
             */
            stale: boolean;
            /**
             * Started At
             * @default null
             */
            started_at: number | null;
        };
        /** BalanceChange */
        BalanceChangeOutput: {
            /** Closing Cash */
            closing_cash: string | null;
            /** Closing Observed At */
            closing_observed_at: string | null;
            /** Currency */
            currency: string;
            /** Delta Cash */
            delta_cash: string | null;
            /** Opening Cash */
            opening_cash: string | null;
            /** Opening Observed At */
            opening_observed_at: string | null;
            /** Reason Code */
            reason_code: ("opening_missing" | "closing_missing" | "closing_stale") | null;
        };
        /** BalanceChangesResponse */
        BalanceChangesResponseOutput: {
            /** Account Id */
            account_id: string | null;
            /** End Day */
            end_day: string | null;
            /** Environment */
            environment: ("live" | "demo") | null;
            /**
             * Flow History
             * @constant
             */
            flow_history: "unverified";
            /**
             * Period
             * @enum {string}
             */
            period: "days" | "session";
            /** Reason Code */
            reason_code: ("account_identity_unavailable" | "session_unavailable" | "opening_missing" | "closing_missing") | null;
            /** Reporting Timezone */
            reporting_timezone: string;
            /** Rows */
            rows: components["schemas"]["BalanceChangeOutput"][];
            /**
             * Server Time
             * Format: date-time
             */
            server_time: string;
            /** Session Id */
            session_id: string | null;
            /** Session Started At */
            session_started_at: string | null;
            /** Start Day */
            start_day: string | null;
        };
        /** BalanceObservation */
        BalanceObservationOutput: {
            /** Available Cash */
            available_cash: string | null;
            /** Available Equity */
            available_equity: string | null;
            /** Cash Balance */
            cash_balance: string | null;
            /** Connector */
            connector: string;
            /** Currency */
            currency: string;
            /** Equity */
            equity: string | null;
            /**
             * Observed At
             * Format: date-time
             */
            observed_at: string;
            /**
             * Present In Latest Snapshot
             * @default true
             */
            present_in_latest_snapshot: boolean;
            /**
             * Source
             * @constant
             */
            source: "okx_account_balance";
            /** Stale */
            stale: boolean;
        };
        /** BalancesResponse */
        BalancesResponseOutput: {
            /** Accounts */
            accounts: components["schemas"]["AccountBalancesOutput"][];
            /** Owner Available */
            owner_available: boolean;
            /**
             * Scope
             * @default account
             * @constant
             */
            scope: "account";
            /**
             * Server Time
             * Format: date-time
             */
            server_time: string;
        };
        /** BootstrapConfig */
        BootstrapConfigOutput: {
            /** Duration Seconds */
            duration_seconds: number;
            /** Max Anchor Move Bps */
            max_anchor_move_bps: string;
            /** Max Market Spread Bps */
            max_market_spread_bps: string;
            /** Max Quote */
            max_quote: string;
            /** Min External Depth Quote */
            min_external_depth_quote: string;
            /** Qualification Seconds */
            qualification_seconds: string;
        };
        /** BootstrapGuardStatus */
        BootstrapGuardStatusOutput: {
            /** Anchor */
            anchor: string;
            /** Expires At */
            expires_at: string | null;
            /** External Ask Quote */
            external_ask_quote: string;
            /** External Bid Quote */
            external_bid_quote: string;
            /** Lower Price */
            lower_price: string;
            /** Market Breakout Available */
            market_breakout_available: boolean;
            /** Market Qualified */
            market_qualified: boolean;
            /** Market Spread Bps */
            market_spread_bps: string | null;
            /** Max Quote */
            max_quote: string;
            /**
             * Price Source
             * @description Configured/model anchor is not independent market fair value.
             * @enum {string}
             */
            price_source: "configured_anchor" | "reference_model" | "market_book";
            /** Qualification Ready */
            qualification_ready: boolean;
            /** Qualification Started At */
            qualification_started_at: string | null;
            /** Qualification Valid Samples */
            qualification_valid_samples: number;
            /** Remaining Seconds */
            remaining_seconds: number | null;
            /** Started At */
            started_at: string | null;
            /**
             * State
             * @enum {string}
             */
            state: "bootstrap" | "market_guarded" | "waiting";
            /** Upper Price */
            upper_price: string;
        };
        /** BootstrapResponse */
        BootstrapResponseOutput: {
            /** Active Google Admins */
            active_google_admins: number;
            /** Basic Auth Enabled */
            basic_auth_enabled: boolean;
            /** Detail */
            detail: string;
            /** Google Admin Ready */
            google_admin_ready: boolean;
            /** Google Auth Enabled */
            google_auth_enabled: boolean;
        };
        /** ChangeAccountRequest */
        ChangeAccountRequest: {
            /**
             * Active
             * @default null
             */
            active: boolean | null;
            /** Expected Version */
            expected_version: number;
            /**
             * Role
             * @default null
             */
            role: ("admin" | "write" | "read") | null;
        };
        /**
         * CloseType
         * @enum {integer}
         */
        CloseTypeOutput: 1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10;
        /** CommandResponse */
        CommandResponseOutput: {
            /**
             * Action
             * @enum {string}
             */
            action: "start" | "switch" | "stop";
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Effective Version */
            effective_version: number;
            /**
             * Error
             * @default null
             */
            error: string | null;
            /** Expected Version */
            expected_version: number;
            /** Id */
            id: string;
            /**
             * Payload
             * @description Original receipt, including historical overrides when present. These legacy fields are not accepted on new commands.
             */
            payload: components["schemas"]["RecordedStartCommandOutput"] | components["schemas"]["RecordedSwitchCommandOutput"] | components["schemas"]["StopCommandOutput"];
            /** Session Id */
            session_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "accepted" | "applying" | "succeeded" | "failed" | "superseded";
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
        };
        /** CommandsPage */
        CommandsPageOutput: {
            /** Items */
            items: components["schemas"]["CommandResponseOutput"][];
            /** Next Cursor */
            next_cursor: string | null;
        };
        /** ConfigurationPolicy */
        ConfigurationPolicyOutput: {
            /**
             * Bound Policies Require Review
             * @default true
             */
            bound_policies_require_review: boolean;
            /**
             * Profile Settings
             * @default yaml_only
             * @constant
             */
            profile_settings: "yaml_only";
            /**
             * Random Settings Source
             * @default yaml
             * @constant
             */
            random_settings_source: "yaml";
            /**
             * Restart Behavior
             * @default restore_persisted_session
             * @constant
             */
            restart_behavior: "restore_persisted_session";
            /** Session Controls */
            session_controls?: string[];
            /**
             * Yaml Change Behavior
             * @default new_sessions_only
             * @constant
             */
            yaml_change_behavior: "new_sessions_only";
        };
        /** CredentialAction */
        CredentialActionOutput: {
            /** Allowed */
            allowed: boolean;
            /** Detail */
            detail: string;
            /**
             * Reason Code
             * @default null
             */
            reason_code: string | null;
        };
        /** CredentialCatalogue */
        CredentialCatalogueOutput: {
            /** Exchanges */
            exchanges: components["schemas"]["ExchangeCredentialDescriptorOutput"][];
            /**
             * Source
             * @enum {string}
             */
            source: "environment" | "postgres_kms";
        };
        /** CredentialCleanupKeyRequest */
        CredentialCleanupKeyRequest: {
            /** Credentials */
            credentials: {
                [key: string]: string;
            };
            /** Expected Control Version */
            expected_control_version: number;
            /** Expected Operation Version */
            expected_operation_version: number;
            /** Expected Version */
            expected_version: number;
            /** Operation Id */
            operation_id: string;
        };
        /** CredentialDisconnectRequest */
        CredentialDisconnectRequest: {
            /** Expected Control Version */
            expected_control_version: number;
            /** Expected Version */
            expected_version: number;
        };
        /** CredentialInputField */
        CredentialInputFieldOutput: {
            /** Label */
            label: string;
            /** Name */
            name: string;
            /** Required */
            required: boolean;
            /** Secret */
            secret: boolean;
        };
        /** CredentialPayload */
        CredentialPayloadOutput: {
            /**
             * Action
             * @enum {string}
             */
            action: "credentials_set" | "credentials_disconnect" | "credentials_cleanup_key" | "credentials_cleanup_retry";
            /** Actor Id */
            actor_id: string;
            /** Actor Kind */
            actor_kind: string;
            /** Bot Id */
            bot_id: string;
            /**
             * Cleanup Operation Id
             * @default null
             */
            cleanup_operation_id: string | null;
            /** Connector */
            connector: string;
            /** Environment */
            environment: string;
            /** Exchange */
            exchange: string;
            /** Expected Control Version */
            expected_control_version: number;
            /**
             * Expected Operation Version
             * @default null
             */
            expected_operation_version: number | null;
            /** Expected Version */
            expected_version: number;
        };
        /** CredentialProgress */
        CredentialProgressOutput: {
            /**
             * Account Verified
             * @default null
             */
            account_verified: boolean | null;
            /**
             * Blocked Stage
             * @default null
             */
            blocked_stage: string | null;
            /**
             * Cleanup Operation Id
             * @default null
             */
            cleanup_operation_id: string | null;
            /**
             * Consumers Detached
             * @default null
             */
            consumers_detached: boolean | null;
            /** Credential Version */
            credential_version: number;
            /**
             * Ledger Confirmed
             * @default null
             */
            ledger_confirmed: boolean | null;
            /**
             * Next Retry At
             * @default null
             */
            next_retry_at: string | null;
            /**
             * Observed At
             * @default null
             */
            observed_at: string | null;
            /**
             * Operation Version
             * @default 0
             */
            operation_version: number;
            /**
             * Operator Action Required
             * @default false
             */
            operator_action_required: boolean;
            /**
             * Orders Terminal Verified
             * @default null
             */
            orders_terminal_verified: boolean | null;
            /**
             * Owner Generation
             * @default null
             */
            owner_generation: number | null;
            /**
             * Owner Uuid
             * @default null
             */
            owner_uuid: string | null;
            /**
             * Position Checkpoints Verified
             * @default null
             */
            position_checkpoints_verified: boolean | null;
            /**
             * Positions Flat Verified
             * @default null
             */
            positions_flat_verified: boolean | null;
            /**
             * Reason Code
             * @default null
             */
            reason_code: string | null;
            /**
             * Remaining Order Count
             * @default null
             */
            remaining_order_count: number | null;
            /**
             * Remaining Position Count
             * @default null
             */
            remaining_position_count: number | null;
            /** Stage */
            stage: string;
        };
        /** CredentialReceipt */
        CredentialReceiptOutput: {
            /**
             * Action
             * @enum {string}
             */
            action: "credentials_set" | "credentials_disconnect" | "credentials_cleanup_key" | "credentials_cleanup_retry";
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Effective Version */
            effective_version: number;
            /**
             * Error
             * @default null
             */
            error: string | null;
            /** Expected Version */
            expected_version: number;
            /** Id */
            id: string;
            payload: components["schemas"]["CredentialPayloadOutput"];
            result: components["schemas"]["CredentialProgressOutput"];
            /**
             * Session Id
             * @default null
             */
            session_id: string | null;
            /**
             * Status
             * @enum {string}
             */
            status: "accepted" | "applying" | "succeeded" | "failed";
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
        };
        /** CredentialRetryRequest */
        CredentialRetryRequest: {
            /** Expected Control Version */
            expected_control_version: number;
            /** Expected Operation Version */
            expected_operation_version: number;
            /** Expected Version */
            expected_version: number;
        };
        /** CredentialSetRequest */
        CredentialSetRequest: {
            /** Credentials */
            credentials: {
                [key: string]: string;
            };
            /** Expected Control Version */
            expected_control_version: number;
            /** Expected Version */
            expected_version: number;
        };
        /** CredentialSlot */
        CredentialSlotOutput: {
            /** Actions */
            actions: {
                [key: string]: components["schemas"]["CredentialActionOutput"];
            };
            /**
             * Changed At
             * @default null
             */
            changed_at: string | null;
            /**
             * Changed By
             * @default null
             */
            changed_by: string | null;
            /**
             * Cleanup Operation Id
             * @default null
             */
            cleanup_operation_id: string | null;
            /** Configured */
            configured: boolean;
            /** Connector */
            connector: string;
            /** Detail */
            detail: string;
            /** Label */
            label: string;
            /**
             * Observed At
             * @default null
             */
            observed_at: string | null;
            /**
             * Operation Id
             * @default null
             */
            operation_id: string | null;
            /**
             * Operation Version
             * @default null
             */
            operation_version: number | null;
            /**
             * Reason Code
             * @default null
             */
            reason_code: string | null;
            /** Status */
            status: string;
            /** Version */
            version: number;
        };
        /** DailyBalance */
        DailyBalanceOutput: {
            /** Account Id */
            account_id: string;
            /** Available Cash */
            available_cash: string | null;
            /** Available Equity */
            available_equity: string | null;
            /** Cash Balance */
            cash_balance: string | null;
            /** Connector */
            connector: string;
            /** Currency */
            currency: string;
            /**
             * Day
             * Format: date
             */
            day: string;
            /** Environment */
            environment: string;
            /** Equity */
            equity: string | null;
            /**
             * Observed At
             * Format: date-time
             */
            observed_at: string;
            /** Reporting Timezone */
            reporting_timezone: string;
            /** Source */
            source: string;
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
        };
        /** DailyBucket */
        DailyBucketOutput: {
            /** Buy Volume Base */
            buy_volume_base: string;
            /** Buy Volume Quote */
            buy_volume_quote: string;
            /** Converted Fill Count */
            converted_fill_count: number;
            /**
             * Day
             * Format: date
             */
            day: string;
            /** Fee In Usdt */
            fee_in_usdt: string | null;
            /** Fees */
            fees: components["schemas"]["DailyFeeOutput"][];
            /** Fill Count */
            fill_count: number;
            /**
             * Funding Paid
             * @description Observed settlement payments; null when no settlement basis is recorded. Consult funding_sync coverage.
             */
            funding_paid: string | null;
            /**
             * Funding Received
             * @description Observed settlement receipts; null when no settlement basis is recorded. Consult funding_sync coverage.
             */
            funding_received: string | null;
            /** Last Event At */
            last_event_at: string | null;
            /**
             * Observed At
             * Format: date-time
             */
            observed_at: string;
            /** Percentage Fee Fill Count */
            percentage_fee_fill_count: number;
            /** Sell Volume Base */
            sell_volume_base: string;
            /** Sell Volume Quote */
            sell_volume_quote: string;
            /**
             * Source
             * @default recorder_tables
             * @constant
             */
            source: "recorder_tables";
            /** Unconverted Fill Count */
            unconverted_fill_count: number;
        };
        /** DailyFee */
        DailyFeeOutput: {
            /** Currency */
            currency: string;
            /** Net */
            net: string;
            /** Paid */
            paid: string;
            /** Rebates */
            rebates: string;
        };
        /** DailyMarket */
        DailyMarketOutput: {
            /** Connector */
            connector: string;
            /** Days */
            days: components["schemas"]["DailyBucketOutput"][];
            /**
             * Funding Status
             * @enum {string}
             */
            funding_status: "not_applicable" | "observed_only";
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
        };
        /** DailyResponse */
        DailyResponseOutput: {
            /**
             * Balance Scope
             * @constant
             */
            balance_scope: "account_last_observed";
            /** Balances */
            balances: components["schemas"]["DailyBalanceOutput"][];
            /**
             * Coverage
             * @constant
             */
            coverage: "observed_recorder_events";
            /**
             * End Day
             * Format: date
             */
            end_day: string;
            /**
             * Freshness
             * @description Fresh database/cached observation or explicitly degraded last-good fallback. server_time remains the original database observation time.
             * @default fresh
             * @enum {string}
             */
            freshness: "fresh" | "stale";
            /**
             * Funding Precision
             * @default decimal_bills_with_legacy_float
             * @constant
             */
            funding_precision: "decimal_bills_with_legacy_float";
            /** @default null */
            funding_sync: components["schemas"]["FundingSyncStatusOutput"] | null;
            /** Markets */
            markets: components["schemas"]["DailyMarketOutput"][];
            /**
             * Message
             * @default null
             */
            message: string | null;
            /**
             * Observation Age Seconds
             * @description Age of a stale fallback; never more than 60 seconds from the original observation.
             * @default null
             */
            observation_age_seconds: number | null;
            /** Reporting Timezone */
            reporting_timezone: string;
            /**
             * Retry After Seconds
             * @description Suggested refresh delay for a stale fallback.
             * @default null
             */
            retry_after_seconds: number | null;
            /**
             * Server Time
             * Format: date-time
             */
            server_time: string;
            /**
             * Start Day
             * Format: date
             */
            start_day: string;
            /**
             * Trade Storage Scale
             * @description PostgreSQL NUMERIC has no fixed storage scale.
             * @default null
             */
            trade_storage_scale: number | null;
        };
        /** DrawdownControllerStatus */
        DrawdownControllerStatusOutput: {
            /** Drawdown Quote */
            drawdown_quote: string | null;
            /** Peak Quote */
            peak_quote: string | null;
            /** Pnl Quote */
            pnl_quote: string | null;
        };
        /** DrawdownRearmCheckRequest */
        DrawdownRearmCheckRequest: {
            /**
             * Expected Catalogue Hash
             * @description Hash from /profiles to review and explicitly apply the deployed Demo controller drawdown limit.
             */
            expected_catalogue_hash?: string | null;
            /** Expected Version */
            expected_version: number;
        };
        /** DrawdownRearmRequest */
        DrawdownRearmRequest: {
            /** Check Id */
            check_id: string;
            /** Confirmation Token */
            confirmation_token: string;
            /**
             * Expected Catalogue Hash
             * @description Hash from /profiles to review and explicitly apply the deployed Demo controller drawdown limit.
             */
            expected_catalogue_hash?: string | null;
            /** Expected Version */
            expected_version: number;
        };
        /** DrawdownStatus */
        DrawdownStatusOutput: {
            /**
             * Breached Controller Id
             * @default null
             */
            breached_controller_id: string | null;
            /** Controllers */
            controllers: {
                [key: string]: components["schemas"]["DrawdownControllerStatusOutput"];
            };
            /** Enabled */
            enabled: boolean;
            /**
             * Fees
             * @constant
             */
            fees: "executor_and_held_trade_quote_fees";
            /**
             * Funding
             * @constant
             */
            funding: "excluded";
            /**
             * Global Drawdown Quote
             * @default null
             */
            global_drawdown_quote: string | null;
            /**
             * Global Peak Quote
             * @default null
             */
            global_peak_quote: string | null;
            /**
             * Global Pnl Quote
             * @default null
             */
            global_pnl_quote: string | null;
            /** Max Controller Drawdown Quote */
            max_controller_drawdown_quote: string | null;
            /** Max Global Drawdown Quote */
            max_global_drawdown_quote: string | null;
            /**
             * Metric
             * @description Covered bot V2 report peak drawdown; not account equity or campaign profit.
             * @constant
             */
            metric: "covered_v2_report_drawdown";
            /**
             * Observed At
             * @default null
             */
            observed_at: string | null;
            /** Operator Action Required */
            operator_action_required: boolean;
            /** Ready */
            ready: boolean;
            /** Reason Code */
            reason_code: string | null;
            /** Scope */
            scope: {
                [key: string]: components["schemas"]["MMDrawdownMarketOutput"];
            };
            /** Stale */
            stale: boolean;
        };
        /** ErrorResponse */
        ErrorResponse: {
            /**
             * Code
             * @default null
             */
            code: string | null;
            /**
             * Detail
             * @default null
             */
            detail: string | null;
            /** Error */
            error: string;
            /** Fields */
            fields?: components["schemas"]["FieldError"][];
            /**
             * Request Id
             * @default null
             */
            request_id: string | null;
            /**
             * Retry
             * @default null
             */
            retry: ("fix_request" | "refresh_state" | "same_request" | "wait" | "contact_support" | "reconnect") | null;
            /**
             * Retry After Seconds
             * @default null
             */
            retry_after_seconds: number | null;
            /** @default null */
            service: components["schemas"]["ServiceStatus"] | null;
        };
        /** ExchangeCredentialDescriptor */
        ExchangeCredentialDescriptorOutput: {
            /** Cleanup Mode */
            cleanup_mode: string;
            /** Connectors */
            connectors: string[];
            /**
             * Disconnect Available
             * @default false
             */
            disconnect_available: boolean;
            /** Environment */
            environment: string;
            /** Exchange */
            exchange: string;
            /** Fields */
            fields: components["schemas"]["CredentialInputFieldOutput"][];
            /**
             * Site
             * @default null
             */
            site: string | null;
        };
        /** ExchangeCredentialStatus */
        ExchangeCredentialStatusOutput: {
            /** Environment */
            environment: string;
            /** Exchange */
            exchange: string;
            /** Slots */
            slots: components["schemas"]["CredentialSlotOutput"][];
            /**
             * Source
             * @enum {string}
             */
            source: "environment" | "postgres_kms";
        };
        /** FeeAmount */
        FeeAmountOutput: {
            /** Amount */
            amount: string;
            /** Token */
            token: string;
        };
        /** FieldError */
        FieldError: {
            /** Code */
            code: string;
            /** Path */
            path: string;
        };
        /** FillView */
        FillViewOutput: {
            /** Amount */
            amount: string;
            /** Connector */
            connector: string;
            /**
             * Conversion Status
             * @enum {string}
             */
            conversion_status: "recorded" | "unavailable" | "legacy_ambiguous";
            fee: components["schemas"]["RecordedFeeOutput"];
            /** Fee In Quote */
            fee_in_quote: string | null;
            /** Id */
            id: string;
            /** Leverage */
            leverage: number;
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
            /** Order Id */
            order_id: string;
            /** Pair */
            pair: string;
            /** Position */
            position: string | null;
            /** Price */
            price: string;
            /** Quote Currency */
            quote_currency: string;
            /**
             * Side
             * @enum {string}
             */
            side: "BUY" | "SELL";
            /**
             * Timestamp
             * Format: date-time
             */
            timestamp: string;
        };
        /** FillsPage */
        FillsPageOutput: {
            /** Items */
            items: components["schemas"]["FillViewOutput"][];
            /** Next Cursor */
            next_cursor: string | null;
        };
        /** FundingSyncStatus */
        FundingSyncStatusOutput: {
            /**
             * Account Id
             * @default null
             */
            account_id: string | null;
            /**
             * Backfill Pending
             * @default false
             */
            backfill_pending: boolean;
            /**
             * Covered From Ms
             * @description Start of the verified bill-read interval; UTC epoch milliseconds.
             * @default null
             */
            covered_from_ms: number | null;
            /**
             * Covered Until Ms
             * @description Exclusive end of the committed interval; not lifetime-history coverage.
             * @default null
             */
            covered_until_ms: number | null;
            /**
             * Environment
             * @default null
             */
            environment: ("live" | "demo") | null;
            /**
             * Error
             * @default null
             */
            error: string | null;
            /**
             * History Gap From Ms
             * @default null
             */
            history_gap_from_ms: number | null;
            /**
             * History Gap Until Ms
             * @default null
             */
            history_gap_until_ms: number | null;
            /**
             * Last Success Ms
             * @default null
             */
            last_success_ms: number | null;
            /**
             * Legacy History Unverified
             * @default null
             */
            legacy_history_unverified: boolean | null;
            /** Pairs */
            pairs?: string[];
            /**
             * Source
             * @default okx_account_bills
             * @constant
             */
            source: "okx_account_bills";
            /**
             * Stale
             * @default true
             */
            stale: boolean;
            /**
             * State
             * @enum {string}
             */
            state: "not_configured" | "waiting" | "backfilling" | "observed" | "unavailable";
        };
        /** HaltCause */
        HaltCauseOutput: {
            /** Automatic Recovery Expected */
            automatic_recovery_expected: boolean;
            /**
             * Category
             * @enum {string}
             */
            category: "technical" | "risk" | "shutdown" | "unknown";
            /** Cleanup Incomplete */
            cleanup_incomplete: boolean;
            /**
             * Component
             * @default null
             */
            component: string | null;
            /** Current Reason Code */
            current_reason_code: string;
            /** Detail */
            detail: string;
            /**
             * Evidence Source
             * @enum {string}
             */
            evidence_source: "persisted" | "legacy_reason" | "unavailable";
            /** Label */
            label: string;
            /**
             * Occurred At
             * @default null
             */
            occurred_at: string | null;
            /** Reason Code */
            reason_code: string;
            /**
             * Revision
             * @default null
             */
            revision: string | null;
            /**
             * Runtime Reason Code
             * @default null
             */
            runtime_reason_code: string | null;
            /**
             * Task
             * @default null
             */
            task: string | null;
            /**
             * Task State
             * @default null
             */
            task_state: ("completed" | "failed" | "cancelled" | "stalled") | null;
        };
        /**
         * InitialPositionConfig
         * @description Configuration for an initial position that the controller should consider.
         *     This is used when the user already has assets in their account and wants
         *     the controller to manage them.
         */
        InitialPositionConfigOutput: {
            /** Amount */
            amount: string;
            /** Connector Name */
            connector_name: string;
            side: components["schemas"]["TradeTypeOutput"];
            /** Trading Pair */
            trading_pair: string;
        };
        /** InventoryReductionConfig */
        InventoryReductionConfigOutput: {
            /**
             * Mode
             * @default disabled
             * @enum {string}
             */
            mode: "disabled" | "close_first";
            /**
             * Price Mode
             * @default null
             */
            price_mode: "breakeven" | null;
        };
        /** InventoryReductionSide */
        InventoryReductionSideOutput: {
            /** Available Base */
            available_base: string;
            /** Effect */
            effect: ("OPEN" | "CLOSE") | null;
            /** Owned Base */
            owned_base: string | null;
            /** Reason Code */
            reason_code: string | null;
            /** Reserved Base */
            reserved_base: string;
            /**
             * Target Leg
             * @enum {string}
             */
            target_leg: "LONG" | "SHORT";
            /** Venue Base */
            venue_base: string;
        };
        /** InventoryReductionStatus */
        InventoryReductionStatusOutput: {
            /** Fee Ready */
            fee_ready: boolean | null;
            /**
             * Mode
             * @constant
             */
            mode: "close_first";
            /** Observed At */
            observed_at: string | null;
            /**
             * Price Mode
             * @constant
             */
            price_mode: "breakeven";
            /** Sides */
            sides: {
                [key: string]: components["schemas"]["InventoryReductionSideOutput"];
            };
            /** Stale */
            stale: boolean;
        };
        /** InventorySkewConfig */
        InventorySkewConfigOutput: {
            /**
             * Enabled
             * @default false
             */
            enabled: boolean;
            /**
             * Inventory Range Multiplier
             * @description Legacy range in multiples of total unskewed base order size; defaults to 1 when neither range is supplied. Omitted in percentage mode.
             */
            inventory_range_multiplier?: string;
            /**
             * Inventory Range Pct
             * @description Half-width as a fraction of observed base+quote cash value: 0.02 is two percentage points. Omit for legacy order-size multiplier mode; the two modes are mutually exclusive.
             */
            inventory_range_pct?: string | null;
            /**
             * Target Base Pct
             * @default 0.5
             */
            target_base_pct: string;
        };
        /** InventorySkewStatus */
        InventorySkewStatusOutput: {
            /** Balance Observed At */
            balance_observed_at: string | null;
            /** Base Cash */
            base_cash: string | null;
            /** Base Pct */
            base_pct: string | null;
            /** Budget Scale */
            budget_scale: string;
            /** Buy Multiplier */
            buy_multiplier: string;
            /** Cash Quote */
            cash_quote: string | null;
            /**
             * Evaluated At
             * Format: date-time
             */
            evaluated_at: string;
            /**
             * Inventory Range Pct
             * @description Effective half-width as a fraction of observed cash value, capped at 0.5 like upstream. Null when skew cannot be evaluated; not a claim that orders can be admitted.
             * @default null
             */
            inventory_range_pct: string | null;
            /**
             * Range Mode
             * @description Range calculation policy; null in older observations.
             * @default null
             */
            range_mode: ("order_size" | "portfolio_pct") | null;
            /** Reason Code */
            reason_code: string | null;
            /**
             * Scope
             * @description Observed spot cash inventory; not an isolated campaign wallet.
             * @constant
             */
            scope: "account_cash";
            /** Sell Multiplier */
            sell_multiplier: string;
            /**
             * State
             * @enum {string}
             */
            state: "active" | "neutral";
            /**
             * Target Base Pct
             * @description Target base fraction of observed base+quote account cash value; null in older observations.
             * @default null
             */
            target_base_pct: string | null;
            /** Valuation Price */
            valuation_price: string | null;
        };
        /** LifeMMConfig */
        LifeMMConfigOutput: {
            /**
             * Buy Amounts Pct
             * @default null
             */
            buy_amounts_pct: string[] | null;
            /**
             * Buy Spreads
             * @default 0.01,0.02
             */
            buy_spreads: number[];
            /**
             * Connector Name
             * @default okx
             * @enum {string}
             */
            connector_name: "okx" | "okx_perpetual";
            /**
             * Controller Name
             * @default life_mm
             */
            controller_name: string;
            /**
             * Controller Type
             * @default market_making
             */
            controller_type: string;
            /**
             * Cooldown Time
             * @default 15
             */
            cooldown_time: number;
            /**
             * Executor Refresh Time
             * @default 300
             */
            executor_refresh_time: number;
            /**
             * Id
             * @description Unique identifier for the controller. Required.
             */
            id: string;
            /**
             * Initial Anchor
             * @default null
             */
            initial_anchor: string | null;
            /**
             * Initial Positions
             * @default []
             */
            initial_positions: components["schemas"]["InitialPositionConfigOutput"][];
            inventory_reduction?: components["schemas"]["InventoryReductionConfigOutput"];
            inventory_skew?: components["schemas"]["InventorySkewConfigOutput"];
            /**
             * Leverage
             * @default 1
             */
            leverage: number;
            /**
             * Manual Kill Switch
             * @default false
             */
            manual_kill_switch: boolean;
            /**
             * Margin Mode
             * @default CROSS
             * @constant
             */
            margin_mode: "CROSS";
            /**
             * Max Base Inventory
             * @default null
             */
            max_base_inventory: string | null;
            /**
             * Max Data Age Seconds
             * @default 10
             */
            max_data_age_seconds: string;
            /**
             * Max Gross Base
             * @default null
             */
            max_gross_base: string | null;
            /**
             * Max Long Base
             * @default null
             */
            max_long_base: string | null;
            /** Max Price */
            max_price: string;
            /**
             * Max Reference Pairs
             * @default 8
             */
            max_reference_pairs: number;
            /**
             * Max Short Base
             * @default null
             */
            max_short_base: string | null;
            /** Min Price */
            min_price: string;
            /**
             * Mm Generation
             * @default null
             */
            mm_generation: number | null;
            /**
             * Mm Session Id
             * @default null
             */
            mm_session_id: string | null;
            perpetual_exposure_budget?: components["schemas"]["PerpetualExposureBudgetOutput"] | null;
            /** @default HEDGE */
            position_mode: components["schemas"]["PositionModeOutput"];
            /**
             * Position Rebalance Threshold Pct
             * @default 0.05
             */
            position_rebalance_threshold_pct: string;
            quote_guards?: components["schemas"]["QuoteGuardConfigOutput"];
            /**
             * Quote Refresh Max Delay Seconds
             * @description Optional bounded delay for rolling ordinary refresh; zero preserves batch refresh. Safety withdrawals are immediate.
             * @default 0
             */
            quote_refresh_max_delay_seconds: number;
            /**
             * Reference Connector
             * @default okx
             * @constant
             */
            reference_connector: "okx";
            /** References */
            references?: components["schemas"]["ReferencePairOutput"][];
            /**
             * Runtime Config Managed
             * @default false
             */
            runtime_config_managed: boolean;
            /**
             * Saved Life Anchor
             * @default null
             */
            saved_life_anchor: string | null;
            /** Saved Source Anchors */
            saved_source_anchors?: {
                [key: string]: string;
            };
            /**
             * Scenario
             * @default sideways
             * @enum {string}
             */
            scenario: "follow_market" | "sideways" | "follow_token";
            /**
             * Sell Amounts Pct
             * @default null
             */
            sell_amounts_pct: string[] | null;
            /**
             * Sell Spreads
             * @default 0.01,0.02
             */
            sell_spreads: number[];
            /** @default null */
            sideways_range: components["schemas"]["SidewaysRangeOutput"] | null;
            /**
             * Skip Rebalance
             * @default true
             */
            skip_rebalance: boolean;
            spread_policy?: components["schemas"]["SpreadPolicyConfigOutput"];
            /**
             * Stop Loss
             * @default null
             */
            stop_loss: string | null;
            /**
             * Take Profit
             * @default null
             */
            take_profit: string | null;
            /** @default 2 */
            take_profit_order_type: components["schemas"]["OrderTypeOutput"];
            /**
             * Time Limit
             * @default null
             */
            time_limit: number | null;
            /**
             * Total Amount Quote
             * @default 100
             */
            total_amount_quote: string;
            /**
             * Trading Pair
             * @default LIFE-USDT
             */
            trading_pair: string;
            /** @default null */
            trailing_stop: components["schemas"]["TrailingStopOutput"] | null;
        };
        /** LiquidityMarket */
        LiquidityMarketOutput: {
            /** Ask Notional */
            ask_notional: string | null;
            /** Best Ask */
            best_ask: string | null;
            /** Best Bid */
            best_bid: string | null;
            /** Bid Notional */
            bid_notional: string | null;
            /**
             * Buy Order Count
             * @default null
             */
            buy_order_count: number | null;
            /** Connector */
            connector: string | null;
            /** Elapsed Seconds */
            elapsed_seconds: number;
            /** Eligible */
            eligible: boolean;
            /** Eligible Seconds */
            eligible_seconds: number;
            /** Observed Seconds */
            observed_seconds: number;
            /** Pair */
            pair: string | null;
            /** @default null */
            quote_activity: components["schemas"]["QuoteActivityOutput"] | null;
            /** Reason Code */
            reason_code: string | null;
            /**
             * Sell Order Count
             * @default null
             */
            sell_order_count: number | null;
            /** Spread Bps */
            spread_bps: string | null;
            /** Two Sided */
            two_sided: boolean;
            /** Two Sided Fraction Of Elapsed */
            two_sided_fraction_of_elapsed: number | null;
            /** Two Sided Seconds */
            two_sided_seconds: number;
            /** Unknown Seconds */
            unknown_seconds: number;
            /** Valid */
            valid: boolean;
            /**
             * Working Orders
             * @default null
             */
            working_orders: components["schemas"]["LiquidityWorkingOrderOutput"][] | null;
            /**
             * Working Orders With Fills
             * @default null
             */
            working_orders_with_fills: number | null;
        };
        /** LiquidityResponse */
        LiquidityResponseOutput: {
            /**
             * Coverage Started At
             * @default null
             */
            coverage_started_at: string | null;
            /**
             * Ended At
             * @default null
             */
            ended_at: string | null;
            /**
             * Generation
             * @default null
             */
            generation: number | null;
            /** Markets */
            markets: {
                [key: string]: components["schemas"]["LiquidityMarketOutput"];
            };
            /**
             * Measurement
             * @constant
             */
            measurement: "sampled_owner_observations";
            /**
             * Observed At
             * @default null
             */
            observed_at: string | null;
            /**
             * Profile Id
             * @default null
             */
            profile_id: string | null;
            /** Session Id */
            session_id: string | null;
            /**
             * Started At
             * @default null
             */
            started_at: string | null;
            /**
             * State
             * @enum {string}
             */
            state: "observed" | "unavailable";
        };
        /** LiquidityWorkingOrder */
        LiquidityWorkingOrderOutput: {
            /** Order Type */
            order_type: string;
            /** Price */
            price: string;
            /** Remaining Notional */
            remaining_notional: string;
            /** Remaining Quantity */
            remaining_quantity: string;
            /**
             * Side
             * @enum {string}
             */
            side: "BUY" | "SELL";
            /**
             * State
             * @enum {string}
             */
            state: "OPEN" | "PARTIALLY_FILLED";
        };
        /** MMDrawdownMarket */
        MMDrawdownMarketOutput: {
            /**
             * Connector Name
             * @enum {string}
             */
            connector_name: "okx" | "okx_perpetual";
            /** Trading Pair */
            trading_pair: string;
        };
        /** MMEventView */
        MMEventViewOutput: {
            /** Bot Id */
            bot_id: string;
            /** Control Version */
            control_version: number;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Event Key */
            event_key: string;
            /** Event Type */
            event_type: string;
            /** Generation */
            generation: number;
            /** Id */
            id: number;
            /** New Profile */
            new_profile: string | null;
            /** Old Profile */
            old_profile: string | null;
            /** Payload */
            payload: {
                [key: string]: unknown;
            };
            /** Principal */
            principal: string | null;
            /** Session Id */
            session_id: string;
            /** Source */
            source: string;
        };
        /** MMEventsPage */
        MMEventsPageOutput: {
            /**
             * Coverage
             * @constant
             */
            coverage: "recorded_transitions_since_migration";
            /**
             * History Complete
             * @description A recorded session-start configuration exists; guard changes are sampled observations.
             */
            history_complete: boolean;
            /** Items */
            items: components["schemas"]["MMEventViewOutput"][];
            /** Next Cursor */
            next_cursor: string | null;
            /** Session Id */
            session_id: string;
        };
        /** MMProfile */
        MMProfileOutput: {
            /**
             * Anchor
             * @default session_start_mid
             * @constant
             */
            anchor: "session_start_mid";
            /**
             * Quote Levels
             * @description Optional profile quote levels for each market.
             */
            quote_levels?: {
                [key: string]: components["schemas"]["MMQuoteLevelsOutput"];
            };
            /** References */
            references?: components["schemas"]["ReferencePairOutput"][];
            /**
             * Scenario
             * @enum {string}
             */
            scenario: "follow_market" | "sideways" | "follow_token";
            /** @default null */
            sideways_range: components["schemas"]["SidewaysRangeOutput"] | null;
        };
        /** MMProfilesConfig */
        MMProfilesConfigOutput: {
            /**
             * Allow Until Stopped
             * @description Allow explicitly requested sessions with no overall expiry; risk policies and random-step deadlines remain active.
             * @default false
             */
            allow_until_stopped: boolean;
            /**
             * Default Duration Mode
             * @description Default for new Start/Switch commands omitting both duration mode and seconds. Until stopped also requires allow_until_stopped.
             * @default timed
             * @enum {string}
             */
            default_duration_mode: "timed" | "until_stopped";
            /**
             * Default Duration Seconds
             * @default 3600
             */
            default_duration_seconds: number;
            /** Markets */
            markets: {
                [key: string]: components["schemas"]["LifeMMConfigOutput"];
            };
            /**
             * Max Controller Drawdown Quote
             * @default null
             */
            max_controller_drawdown_quote: string | null;
            /**
             * Max Duration Seconds
             * @default 86400
             */
            max_duration_seconds: number;
            /**
             * Max Global Drawdown Quote
             * @default null
             */
            max_global_drawdown_quote: string | null;
            /** Max Total Amount Quote */
            max_total_amount_quote: string;
            /**
             * Min Duration Seconds
             * @default 60
             */
            min_duration_seconds: number;
            /** Profiles */
            profiles: {
                [key: string]: components["schemas"]["MMProfileOutput"];
            };
            random: components["schemas"]["RandomSelectionOutput"];
            /**
             * Reference Connector
             * @default okx
             * @constant
             */
            reference_connector: "okx";
            /** @default null */
            spot_outflow: components["schemas"]["SpotOutflowConfigOutput"] | null;
        };
        /** MMQuoteLevel */
        MMQuoteLevelOutput: {
            /**
             * Spread Pct
             * @description Distance from the target price in percent. Use 0.5 for 0.5%.
             */
            spread_pct: string;
            /**
             * Weight
             * @description Relative share of the market quote budget across both sides.
             * @default 1
             */
            weight: string;
        };
        /** MMQuoteLevels */
        MMQuoteLevelsOutput: {
            /** Buy */
            buy: components["schemas"]["MMQuoteLevelOutput"][];
            /** Sell */
            sell: components["schemas"]["MMQuoteLevelOutput"][];
        };
        /** MMSessionRequest */
        MMSessionRequestOutput: {
            /**
             * Duration Mode
             * @default timed
             * @enum {string}
             */
            duration_mode: "timed" | "until_stopped";
            /**
             * Duration Seconds
             * @default null
             */
            duration_seconds: number | null;
            /**
             * Market Mode
             * @enum {string}
             */
            market_mode: "spot" | "perpetual" | "both";
            /**
             * Profile Id
             * @default null
             */
            profile_id: string | null;
            /**
             * Profile Ids
             * @default null
             */
            profile_ids: string[] | null;
            /**
             * References
             * @default null
             */
            references: components["schemas"]["ReferencePairOutput"][] | null;
            /**
             * Selection
             * @default fixed
             * @enum {string}
             */
            selection: "fixed" | "random";
            /**
             * Step Duration Seconds
             * @default null
             */
            step_duration_seconds: number | null;
        };
        /** MarketReadiness */
        MarketReadinessOutput: {
            /** Admitted */
            admitted: boolean;
            /**
             * Base Asset
             * @description Base asset of this observed pair; null for an unrecognized pair. Independent of readiness, never a reference-basket asset.
             * @default null
             */
            base_asset: string | null;
            /** Connector */
            connector: string;
            /**
             * @description Last local reduction-capacity evaluation; null when disabled. Never order admission or current quote availability.
             * @default null
             */
            inventory_reduction: components["schemas"]["InventoryReductionStatusOutput"] | null;
            /** @default null */
            inventory_skew: components["schemas"]["InventorySkewStatusOutput"] | null;
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
            /** Pair */
            pair: string;
            /**
             * Quote Asset
             * @description Quote asset of this observed pair; null for an unrecognized pair. Use balance.currency and fee.token for those observations.
             * @default null
             */
            quote_asset: string | null;
            /** @default null */
            quote_guard: components["schemas"]["QuoteGuardStatusOutput"] | null;
            /** Ready */
            ready: boolean;
            /** Reason */
            reason: string | null;
            /** Reference Price */
            reference_price: string | null;
            /** @default null */
            spread_policy: components["schemas"]["SpreadPolicyStatusOutput"] | null;
        };
        /** ObservationStatus */
        ObservationStatusOutput: {
            /**
             * Observed At
             * @default null
             */
            observed_at: string | null;
            /**
             * Reason Code
             * @default null
             */
            reason_code: string | null;
            /** Session Matches */
            session_matches: boolean;
            /** Stale */
            stale: boolean;
        };
        /** OperatorStatus */
        OperatorStatusOutput: {
            /** Detail */
            detail: string;
            /** Label */
            label: string;
            /**
             * Next Action
             * @enum {string}
             */
            next_action: "wait" | "contact_support" | "start" | "monitor" | "check_recovery";
            /**
             * State
             * @enum {string}
             */
            state: "unavailable" | "needs_attention" | "stopped" | "preparing" | "switching" | "stopping" | "waiting" | "running";
        };
        /** OrderDetail */
        OrderDetailOutput: {
            /** Fills Url */
            fills_url: string;
            order: components["schemas"]["OrderViewOutput"];
            /** Timeline */
            timeline: components["schemas"]["OrderTimelineOutput"][];
            /** Timeline Truncated */
            timeline_truncated: boolean;
        };
        /** OrderRecoverySupervisorStatus */
        OrderRecoverySupervisorStatusOutput: {
            /** Order Id */
            order_id: string;
            /** Session Id */
            session_id: string;
        };
        /** OrderTimeline */
        OrderTimelineOutput: {
            /** Id */
            id: number;
            /** Status */
            status: string;
            /**
             * Timestamp
             * Format: date-time
             */
            timestamp: string;
        };
        /**
         * OrderType
         * @enum {integer}
         */
        OrderTypeOutput: 1 | 2 | 3 | 4 | 5 | 6;
        /** OrderView */
        OrderViewOutput: {
            /** Amount */
            amount: string;
            /** Connector */
            connector: string;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Creation Pending */
            creation_pending: boolean;
            /**
             * Exchange Error Code
             * @description Correlated exchange rejection code, or null when unavailable.
             * @default null
             */
            exchange_error_code: string | null;
            /** Exchange Order Id */
            exchange_order_id: string | null;
            /**
             * Failure Reason
             * @description Verified order rejection reason, or null when evidence is unavailable.
             * @default null
             */
            failure_reason: string | null;
            /** Id */
            id: string;
            /** Leverage */
            leverage: number;
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
            /** Order Type */
            order_type: string;
            /** Pair */
            pair: string;
            /** Position */
            position: string | null;
            /** Price */
            price: string;
            /**
             * Progress Basis
             * @default null
             */
            progress_basis: ("recorded_fills_only" | "provisional_order" | "inconsistent_recording") | null;
            /**
             * Recorded Filled Amount
             * @default null
             */
            recorded_filled_amount: string | null;
            /**
             * Recorded Remaining Amount
             * @description Original amount minus recorded fills, not exchange resting quantity. Can remain positive after cancellation; null for provisional/inconsistent orders.
             * @default null
             */
            recorded_remaining_amount: string | null;
            /** Side */
            side: ("BUY" | "SELL") | null;
            /** Status */
            status: string;
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
        };
        /** OrdersPage */
        OrdersPageOutput: {
            /** Items */
            items: components["schemas"]["OrderViewOutput"][];
            /** Next Cursor */
            next_cursor: string | null;
        };
        /** OverviewAccountEquity */
        OverviewAccountEquityOutput: {
            /**
             * Currency
             * @default USD
             * @constant
             */
            currency: "USD";
            /**
             * Source
             * @constant
             */
            source: "okx_account_balance_total_eq";
            /**
             * Total Usd
             * @description Whole-account totalEq from OKX, once; not USDT, free cash or allocated capital. Includes venue position PnL already.
             */
            total_usd: string;
        };
        /** OverviewAccountScope */
        OverviewAccountScopeOutput: {
            /** Account Ids */
            account_ids: string[];
            /** Environment */
            environment: ("live" | "demo") | null;
            /**
             * Identity Verified
             * @default false
             */
            identity_verified: boolean;
            /**
             * Site
             * @default null
             */
            site: ("www" | "app" | "my") | null;
        };
        /** OverviewCapitalAllocated */
        OverviewCapitalAllocatedOutput: {
            /** Life */
            life: string;
            /**
             * Source
             * @constant
             */
            source: "session_configuration";
            /** Usdt */
            usdt: string;
        };
        /** OverviewCoverageMinute */
        OverviewCoverageMinuteOutput: {
            /**
             * Eligibility Unknown Seconds
             * @default 0
             */
            eligibility_unknown_seconds: number;
            /**
             * Eligible Seconds
             * @default 0
             */
            eligible_seconds: number;
            /**
             * Minute Ts
             * Format: date-time
             */
            minute_ts: string;
            /** Observed Seconds */
            observed_seconds: number;
            /**
             * Restricted Seconds
             * @default 0
             */
            restricted_seconds: number;
            /** Restriction Seconds */
            restriction_seconds?: {
                [key: string]: number;
            };
            /**
             * Two Sided Eligible Seconds
             * @default 0
             */
            two_sided_eligible_seconds: number;
            /** Two Sided Seconds */
            two_sided_seconds: number;
            /** Unknown Seconds */
            unknown_seconds: number;
        };
        /** OverviewDepthLevel */
        OverviewDepthLevelOutput: {
            /** Ask Usdt */
            ask_usdt: string;
            /** Bid Usdt */
            bid_usdt: string;
            /** Offset Bps */
            offset_bps: number;
        };
        /** OverviewDepth */
        OverviewDepthOutput: {
            /**
             * Basis
             * @constant
             */
            basis: "own_working_orders";
            /**
             * Levels
             * @description Cumulative remaining own order notional within offset_bps of mid.
             */
            levels: components["schemas"]["OverviewDepthLevelOutput"][];
            /** Reference Mid */
            reference_mid: string;
        };
        /** OverviewHoldBenchmark */
        OverviewHoldBenchmarkOutput: {
            /**
             * Baseline At
             * Format: date-time
             */
            baseline_at: string;
            /**
             * Basis
             * @constant
             */
            basis: "initial_spot_assets";
            /** Hold Pnl Usdt */
            hold_pnl_usdt: string;
            /** Initial Life */
            initial_life: string;
            /** Initial Usdt */
            initial_usdt: string;
            /**
             * Outperform Usdt
             * @description session_pnl_usdt minus hold_pnl_usdt.
             */
            outperform_usdt: string;
            /** Session Pnl Usdt */
            session_pnl_usdt: string;
            /**
             * Transfer Treatment
             * @constant
             */
            transfer_treatment: "excluded_from_both";
            valuation: components["schemas"]["OverviewValuationOutput"];
        };
        /** OverviewInventoryLimit */
        OverviewInventoryLimitOutput: {
            /** Asset */
            asset: string;
            /** Controller Id */
            controller_id: string;
            /**
             * Exposure Basis
             * @default null
             */
            exposure_basis: "engine_cap_assessment" | null;
            /**
             * Exposure Observed At
             * @default null
             */
            exposure_observed_at: string | null;
            /**
             * Gross Limit
             * @default null
             */
            gross_limit: string | null;
            /**
             * Inventory Limit
             * @description Null if policy defines no absolute quantity limit.
             */
            inventory_limit: string | null;
            /**
             * Long Exposure
             * @default null
             */
            long_exposure: string | null;
            /**
             * Long Limit
             * @default null
             */
            long_limit: string | null;
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
            /** Pair */
            pair: string;
            /**
             * Short Exposure
             * @default null
             */
            short_exposure: string | null;
            /**
             * Short Limit
             * @default null
             */
            short_limit: string | null;
        };
        /** OverviewMarketData */
        OverviewMarketDataOutput: {
            /** Connector */
            connector: string;
            coverage: components["schemas"]["OverviewObservation_OverviewRollingCoverage_Output"];
            depth: components["schemas"]["OverviewObservation_OverviewDepth_Output"];
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
            /** Pair */
            pair: string;
            post_fill_recovery: components["schemas"]["OverviewObservation_OverviewPostFillRecovery_Output"];
            slippage_estimate: components["schemas"]["OverviewObservation_OverviewSlippage_Output"];
            spread_target?: components["schemas"]["OverviewObservation_OverviewSpreadTarget_Output"];
        };
        /** OverviewMarketFees */
        OverviewMarketFeesOutput: {
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
            /** Total Usdt */
            total_usdt: string;
        };
        /** OverviewObservation[OverviewAccountEquity] */
        OverviewObservation_OverviewAccountEquity_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewAccountEquityOutput"] | null;
        };
        /** OverviewObservation[OverviewCapitalAllocated] */
        OverviewObservation_OverviewCapitalAllocated_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewCapitalAllocatedOutput"] | null;
        };
        /** OverviewObservation[OverviewDepth] */
        OverviewObservation_OverviewDepth_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewDepthOutput"] | null;
        };
        /** OverviewObservation[OverviewHoldBenchmark] */
        OverviewObservation_OverviewHoldBenchmark_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewHoldBenchmarkOutput"] | null;
        };
        /** OverviewObservation[OverviewPortfolio] */
        OverviewObservation_OverviewPortfolio_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewPortfolioOutput"] | null;
        };
        /** OverviewObservation[OverviewPostFillRecovery] */
        OverviewObservation_OverviewPostFillRecovery_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewPostFillRecoveryOutput"] | null;
        };
        /** OverviewObservation[OverviewQuoteBudget] */
        OverviewObservation_OverviewQuoteBudget_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewQuoteBudgetOutput"] | null;
        };
        /** OverviewObservation[OverviewRollingCoverage] */
        OverviewObservation_OverviewRollingCoverage_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewRollingCoverageOutput"] | null;
        };
        /** OverviewObservation[OverviewSessionDelta] */
        OverviewObservation_OverviewSessionDelta_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewSessionDeltaOutput"] | null;
        };
        /** OverviewObservation[OverviewSessionFees] */
        OverviewObservation_OverviewSessionFees_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewSessionFeesOutput"] | null;
        };
        /** OverviewObservation[OverviewSlippage] */
        OverviewObservation_OverviewSlippage_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewSlippageOutput"] | null;
        };
        /** OverviewObservation[OverviewSpreadTarget] */
        OverviewObservation_OverviewSpreadTarget_Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            value: components["schemas"]["OverviewSpreadTargetOutput"] | null;
        };
        /** OverviewObservation[list[OverviewInventoryLimit]] */
        OverviewObservation_list_OverviewInventoryLimit__Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            /** Value */
            value: components["schemas"]["OverviewInventoryLimitOutput"][] | null;
        };
        /** OverviewObservation[list[OverviewReferencePrice]] */
        OverviewObservation_list_OverviewReferencePrice__Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            /** Value */
            value: components["schemas"]["OverviewReferencePriceOutput"][] | null;
        };
        /** OverviewObservation[list[OverviewReservedBalance]] */
        OverviewObservation_list_OverviewReservedBalance__Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            /** Value */
            value: components["schemas"]["OverviewReservedBalanceOutput"][] | null;
        };
        /** OverviewObservation[list[OverviewRiskRule]] */
        OverviewObservation_list_OverviewRiskRule__Output: {
            /** Observed At */
            observed_at: string | null;
            /** Stale */
            stale: boolean;
            /** Unavailable Reason */
            unavailable_reason: string | null;
            /** Value */
            value: components["schemas"]["OverviewRiskRuleOutput"][] | null;
        };
        /** OverviewPortfolioAsset */
        OverviewPortfolioAssetOutput: {
            /** Asset */
            asset: string;
            /** Equity */
            equity: string;
            /** Value Usdt */
            value_usdt: string;
        };
        /** OverviewPortfolio */
        OverviewPortfolioOutput: {
            /** Assets */
            assets?: components["schemas"]["OverviewPortfolioAssetOutput"][];
            /** Life Usdt */
            life_usdt: string;
            /** Other Assets Usdt */
            other_assets_usdt: string;
            /**
             * Total Usdt
             * @description Account equity; include perp unrealized PnL once, do not double count margin.
             */
            total_usdt: string;
            /**
             * Usdt
             * @description USDT equity component, not available cash.
             */
            usdt: string;
            valuation: components["schemas"]["OverviewValuationOutput"];
        };
        /** OverviewPostFillRecovery */
        OverviewPostFillRecoveryOutput: {
            /**
             * Basis
             * @constant
             */
            basis: "fill_to_acknowledged_two_sided_quotes";
            /** History Complete */
            history_complete: boolean;
            /**
             * Measurement
             * @default sampled_upper_bound
             * @constant
             */
            measurement: "sampled_upper_bound";
            /** P50 Seconds */
            p50_seconds: number | null;
            /** P95 Seconds */
            p95_seconds: number | null;
            /** Pending Count */
            pending_count: number;
            /** Recovered Count */
            recovered_count: number;
            /**
             * Window End
             * Format: date-time
             */
            window_end: string;
            /**
             * Window Start
             * Format: date-time
             */
            window_start: string;
        };
        /** OverviewQuoteBudgetMarket */
        OverviewQuoteBudgetMarketOutput: {
            /** Budget Usdt */
            budget_usdt: string;
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
        };
        /** OverviewQuoteBudget */
        OverviewQuoteBudgetOutput: {
            /**
             * Basis
             * @default configured_working_orders_notional
             * @constant
             */
            basis: "configured_working_orders_notional";
            /** By Market */
            by_market: components["schemas"]["OverviewQuoteBudgetMarketOutput"][];
            /**
             * Source
             * @constant
             */
            source: "pinned_session_catalogue";
            /** Total Usdt */
            total_usdt: string;
        };
        /** OverviewReferencePrice */
        OverviewReferencePriceOutput: {
            /**
             * Anchor At
             * Format: date-time
             */
            anchor_at: string;
            /** Anchor Price */
            anchor_price: string;
            /** Connector */
            connector: string;
            /** Controller Id */
            controller_id: string;
            /**
             * Last Price
             * @description Current fresh reference midpoint, not last traded price.
             */
            last_price: string;
            /** Pair */
            pair: string;
            /**
             * Price Basis
             * @default mid
             * @constant
             */
            price_basis: "mid";
            /**
             * Price Observed At
             * Format: date-time
             */
            price_observed_at: string;
        };
        /** OverviewReservedBalance */
        OverviewReservedBalanceOutput: {
            /** Asset */
            asset: string;
            /** Free */
            free: string | null;
            /**
             * Reserved For Open Orders
             * @description Exchange-confirmed reservation, not equity minus free.
             */
            reserved_for_open_orders: string | null;
        };
        /** OverviewRiskRule */
        OverviewRiskRuleOutput: {
            /** Controller Id */
            controller_id: string | null;
            /** Current */
            current: string | null;
            /** Lower Limit */
            lower_limit: string | null;
            /** Market */
            market: ("spot" | "perpetual") | null;
            /** Rule Id */
            rule_id: string;
            /**
             * Status
             * @enum {string}
             */
            status: "ok" | "violated" | "disabled" | "unknown";
            /**
             * Unavailable Reason
             * @default null
             */
            unavailable_reason: string | null;
            /** Unit */
            unit: string;
            /** Upper Limit */
            upper_limit: string | null;
        };
        /** OverviewRollingCoverage */
        OverviewRollingCoverageOutput: {
            /**
             * Conditional Eligible Fraction
             * @default null
             */
            conditional_eligible_fraction: number | null;
            /**
             * Conservative Eligible Fraction
             * @default null
             */
            conservative_eligible_fraction: number | null;
            /** Elapsed Seconds */
            elapsed_seconds: number;
            /**
             * Eligibility Unknown Seconds
             * @default 0
             */
            eligibility_unknown_seconds: number;
            /**
             * Eligible Seconds
             * @default 0
             */
            eligible_seconds: number;
            /** Full Window */
            full_window: boolean;
            /**
             * Measurement
             * @default sampled_interval_lower_bound
             * @constant
             */
            measurement: "sampled_interval_lower_bound";
            /**
             * Measurement Ready
             * @default false
             */
            measurement_ready: boolean;
            /**
             * Measurement Reason
             * @default eligibility_history_unavailable
             */
            measurement_reason: string | null;
            /** Observed Seconds */
            observed_seconds: number;
            /** Per Minute */
            per_minute: components["schemas"]["OverviewCoverageMinuteOutput"][] | null;
            /**
             * Restricted Seconds
             * @default 0
             */
            restricted_seconds: number;
            /** Restriction Seconds */
            restriction_seconds?: {
                [key: string]: number;
            };
            /**
             * Rolling 30M Fraction
             * @description two_sided_seconds / elapsed_seconds; unknown remains in denominator.
             */
            rolling_30m_fraction: number | null;
            /** Target Fraction */
            target_fraction: number | null;
            /**
             * Two Sided Eligible Seconds
             * @default 0
             */
            two_sided_eligible_seconds: number;
            /** Two Sided Seconds */
            two_sided_seconds: number;
            /** Unknown Seconds */
            unknown_seconds: number;
            /**
             * Window End
             * Format: date-time
             */
            window_end: string;
            /**
             * Window Seconds
             * @constant
             */
            window_seconds: 1800;
            /**
             * Window Start
             * Format: date-time
             */
            window_start: string;
        };
        /** OverviewSessionDelta */
        OverviewSessionDeltaOutput: {
            /** Adjusted For Transfers */
            adjusted_for_transfers: boolean;
            /**
             * Baseline At
             * Format: date-time
             */
            baseline_at: string;
            /** Baseline Total Usdt */
            baseline_total_usdt: string;
            /**
             * Net Transfers Usdt
             * @description Net external inflows valued at transfer time; null when incomplete.
             */
            net_transfers_usdt: string | null;
            /**
             * Pct
             * @description Percentage points: 0.82 means 0.82%; delta / baseline * 100; null if baseline <= 0.
             */
            pct: string | null;
            /**
             * Through At
             * Format: date-time
             */
            through_at: string;
            /**
             * Usdt
             * @description End equity minus baseline minus net inflows; null if transfers unknown.
             */
            usdt: string | null;
        };
        /** OverviewSessionFees */
        OverviewSessionFeesOutput: {
            /**
             * Backfill Processed Fill Count
             * @default null
             */
            backfill_processed_fill_count: number | null;
            /** By Market */
            by_market: components["schemas"]["OverviewMarketFeesOutput"][] | null;
            /**
             * Caught Up At
             * @default null
             */
            caught_up_at: string | null;
            /**
             * Conversion Basis
             * @constant
             */
            conversion_basis: "at_fill";
            /** History Complete */
            history_complete: boolean;
            /**
             * Processed Fill Count
             * @default null
             */
            processed_fill_count: number | null;
            /**
             * Processing Projection Version
             * @default null
             */
            processing_projection_version: number | null;
            /**
             * Processing State
             * @default ready
             * @enum {string}
             */
            processing_state: "ready" | "catching_up";
            /**
             * Reported Projection Version
             * @default null
             */
            reported_projection_version: number | null;
            /**
             * Through At
             * Format: date-time
             */
            through_at: string;
            /**
             * Total Usdt
             * @description Signed cost: positive paid, negative rebate; converted at fill time.
             */
            total_usdt: string;
        };
        /** OverviewSession */
        OverviewSessionOutput: {
            benchmark_hold: components["schemas"]["OverviewObservation_OverviewHoldBenchmark_Output"];
            capital_allocated: components["schemas"]["OverviewObservation_OverviewCapitalAllocated_Output"];
            delta: components["schemas"]["OverviewObservation_OverviewSessionDelta_Output"];
            fees: components["schemas"]["OverviewObservation_OverviewSessionFees_Output"];
            quote_budget?: components["schemas"]["OverviewObservation_OverviewQuoteBudget_Output"];
        };
        /** OverviewSlippageEstimate */
        OverviewSlippageEstimateOutput: {
            /** Expected Slippage Bps */
            expected_slippage_bps: string | null;
            /** Notional Usdt */
            notional_usdt: string;
            /**
             * Side
             * @enum {string}
             */
            side: "BUY" | "SELL";
            /** Sufficient Depth */
            sufficient_depth: boolean;
        };
        /** OverviewSlippage */
        OverviewSlippageOutput: {
            /**
             * Basis
             * @constant
             */
            basis: "exchange_order_book";
            /** Estimates */
            estimates: components["schemas"]["OverviewSlippageEstimateOutput"][];
            /**
             * Notional Basis
             * @default reference_mid
             * @constant
             */
            notional_basis: "reference_mid";
            /**
             * Own Orders Excluded
             * @default true
             * @constant
             */
            own_orders_excluded: true;
            /** Reference Mid */
            reference_mid: string;
        };
        /** OverviewSpreadTarget */
        OverviewSpreadTargetOutput: {
            /**
             * Basis
             * @constant
             */
            basis: "two_sided_primary_plan";
            /** Buy Distance Bps */
            buy_distance_bps: string;
            /** Sell Distance Bps */
            sell_distance_bps: string;
            /**
             * Source
             * @enum {string}
             */
            source: "controller_spread_policy" | "controller_config";
            /** Target Bps */
            target_bps: string;
        };
        /**
         * OverviewSupplement
         * @description Account/session observations only; never changes quote, sizing or risk enforcement.
         */
        OverviewSupplementOutput: {
            account_equity?: components["schemas"]["OverviewObservation_OverviewAccountEquity_Output"];
            account_scope: components["schemas"]["OverviewAccountScopeOutput"];
            balances: components["schemas"]["OverviewObservation_list_OverviewReservedBalance__Output"];
            /**
             * Contract Version
             * @constant
             */
            contract_version: 1;
            inventory_limits: components["schemas"]["OverviewObservation_list_OverviewInventoryLimit__Output"];
            /** Markets */
            markets: components["schemas"]["OverviewMarketDataOutput"][];
            portfolio: components["schemas"]["OverviewObservation_OverviewPortfolio_Output"];
            references: components["schemas"]["OverviewObservation_list_OverviewReferencePrice__Output"];
            risk_rules: components["schemas"]["OverviewObservation_list_OverviewRiskRule__Output"];
            /**
             * Server Time
             * Format: date-time
             */
            server_time: string;
            session: components["schemas"]["OverviewSessionOutput"];
            /** Session Id */
            session_id: string | null;
            /** Session Started At */
            session_started_at: string | null;
        };
        /** OverviewValuation */
        OverviewValuationOutput: {
            /**
             * Currency
             * @constant
             */
            currency: "USDT";
            /** Prices */
            prices: components["schemas"]["OverviewValuationPriceOutput"][];
            /**
             * Valuation Mark
             * @enum {string}
             */
            valuation_mark: "mid" | "mark";
            /**
             * Valued At
             * Format: date-time
             */
            valued_at: string;
        };
        /** OverviewValuationPrice */
        OverviewValuationPriceOutput: {
            /** Asset */
            asset: string;
            /** Connector */
            connector: string;
            /**
             * Observed At
             * Format: date-time
             */
            observed_at: string;
            /** Pair */
            pair: string;
            /** Price Usdt */
            price_usdt: string;
        };
        /** PerformanceMarket */
        PerformanceMarketOutput: {
            /**
             * Coverage
             * @enum {string}
             */
            coverage: "observed" | "unavailable";
            /** Daily Statistics Url */
            daily_statistics_url: string;
            /**
             * Funding Status
             * @enum {string}
             */
            funding_status: "not_applicable" | "observed_only";
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
            /** Observations */
            observations: components["schemas"]["PerformanceObservationOutput"][];
        };
        /** PerformanceObservation */
        PerformanceObservationOutput: {
            /** Connector */
            connector: string;
            /** Controller Id */
            controller_id: string;
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
            /**
             * Observed At
             * Format: date-time
             */
            observed_at: string;
            /** Pair */
            pair: string;
            report: components["schemas"]["PerformanceReportOutput"];
            /**
             * Source
             * @constant
             */
            source: "v2_controller_report_cache";
            /** Stale */
            stale: boolean;
            /**
             * Valuation Basis
             * @constant
             */
            valuation_basis: "executor_and_position_hold_reports";
        };
        /** PerformanceReport */
        PerformanceReportOutput: {
            /**
             * Close Type Counts
             * @default {}
             */
            close_type_counts: {
                [key: string]: number;
            };
            /**
             * Global Pnl Pct
             * @default 0
             */
            global_pnl_pct: string;
            /**
             * Global Pnl Quote
             * @default 0
             */
            global_pnl_quote: string;
            /**
             * Positions Summary
             * @default []
             */
            positions_summary: unknown[];
            /**
             * Realized Pnl Pct
             * @default 0
             */
            realized_pnl_pct: string;
            /**
             * Realized Pnl Quote
             * @default 0
             */
            realized_pnl_quote: string;
            /**
             * Unrealized Pnl Pct
             * @default 0
             */
            unrealized_pnl_pct: string;
            /**
             * Unrealized Pnl Quote
             * @default 0
             */
            unrealized_pnl_quote: string;
            /**
             * Volume Traded
             * @default 0
             */
            volume_traded: string;
        };
        /** PerformanceResponse */
        PerformanceResponseOutput: {
            /** Markets */
            markets: components["schemas"]["PerformanceMarketOutput"][];
            /** Owner Available */
            owner_available: boolean;
            /**
             * Scope
             * @default controller_lifetime_and_active_exposure
             * @constant
             */
            scope: "controller_lifetime_and_active_exposure";
            /**
             * Server Time
             * Format: date-time
             */
            server_time: string;
        };
        /** PerpetualExposureBudget */
        PerpetualExposureBudgetOutput: {
            /** Allocated Capital Quote */
            allocated_capital_quote: string;
            /** Max Gross Pct */
            max_gross_pct: string;
            /** Max Long Pct */
            max_long_pct: string;
            /**
             * Max Mark Age Seconds
             * @default 15
             */
            max_mark_age_seconds: number;
            /** Max Short Pct */
            max_short_pct: string;
        };
        /** PositionMarket */
        PositionMarketOutput: {
            /** Connector */
            connector: string;
            /**
             * Coverage
             * @enum {string}
             */
            coverage: "observed" | "unavailable" | "not_applicable";
            /** Items */
            items?: components["schemas"]["PositionObservationOutput"][];
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
            /**
             * Observed At
             * @default null
             */
            observed_at: string | null;
            /** Pair Observations */
            pair_observations?: {
                [key: string]: string;
            };
            /**
             * Source
             * @default okx_account_positions
             * @constant
             */
            source: "okx_account_positions";
            /**
             * Stale
             * @default true
             */
            stale: boolean;
        };
        /**
         * PositionMode
         * @enum {string}
         */
        PositionModeOutput: "HEDGE" | "ONEWAY";
        /** PositionObservation */
        PositionObservationOutput: {
            /** Amount */
            amount: string;
            /** Entry Price */
            entry_price: string;
            /** Leverage */
            leverage: string;
            /**
             * Liquidation Price
             * @default null
             */
            liquidation_price: string | null;
            /**
             * Margin
             * @default null
             */
            margin: string | null;
            /**
             * Margin Mode
             * @default null
             */
            margin_mode: string | null;
            /**
             * Mark Price
             * @default null
             */
            mark_price: string | null;
            /**
             * Observed At
             * @default null
             */
            observed_at: string | null;
            /** Pair */
            pair: string;
            /**
             * Side
             * @enum {string}
             */
            side: "LONG" | "SHORT";
            /** Stale */
            stale: boolean;
            /** Unrealized Pnl */
            unrealized_pnl: string;
        };
        /** PositionsResponse */
        PositionsResponseOutput: {
            /** Markets */
            markets: components["schemas"]["PositionMarketOutput"][];
            /** Owner Available */
            owner_available: boolean;
            /**
             * Server Time
             * Format: date-time
             */
            server_time: string;
        };
        /** PrincipalResponse */
        PrincipalResponseOutput: {
            /**
             * Email
             * @default null
             */
            email: string | null;
            /** Id */
            id: string;
            /**
             * Kind
             * @enum {string}
             */
            kind: "basic" | "google";
            /** Permissions */
            permissions: {
                [key: string]: boolean;
            };
            /**
             * Role
             * @enum {string}
             */
            role: "admin" | "write" | "read";
            /** Role Label */
            role_label: string;
        };
        /** ProfilesResponse */
        ProfilesResponseOutput: {
            catalogue: components["schemas"]["MMProfilesConfigOutput"];
            /**
             * Catalogue Hash
             * @default null
             */
            catalogue_hash: string | null;
            configuration_policy?: components["schemas"]["ConfigurationPolicyOutput"];
            /** Duration Modes */
            duration_modes?: ("timed" | "until_stopped")[];
            /** Market Modes */
            market_modes: ("spot" | "perpetual" | "both")[];
            /** @default null */
            process_identity: components["schemas"]["RuntimeIdentityOutput"] | null;
            /** Reporting Timezone */
            reporting_timezone: string;
        };
        /** QuoteActivity */
        QuoteActivityOutput: {
            /** Detail */
            detail: string;
            /**
             * Fill Observation
             * @enum {string}
             */
            fill_observation: "fills_on_working_orders" | "no_fills_on_working_orders" | "not_applicable" | "unavailable";
            /**
             * Fill Observation Basis
             * @description Only current acknowledged working orders; not session fill history.
             * @constant
             */
            fill_observation_basis: "current_working_orders";
            /** Label */
            label: string;
            /**
             * No Quote Seconds
             * @description Continuously sampled absence of all working quotes; resets on gaps, restart or generation change.
             */
            no_quote_seconds: number | null;
            /** Proposal Observed At */
            proposal_observed_at: string | null;
            /** Sides */
            sides: {
                [key: string]: components["schemas"]["QuoteSideActivityOutput"];
            };
            /**
             * State
             * @enum {string}
             */
            state: "orders_working" | "one_sided" | "no_quotes" | "unavailable" | "idle";
            /** Warning Active */
            warning_active: boolean;
            /**
             * Warning After Seconds
             * @description Deployment monitoring threshold; 0 disables warnings. Does not change trading limits.
             */
            warning_after_seconds: number;
        };
        /** QuoteGuardConfig */
        QuoteGuardConfigOutput: {
            /** @default null */
            bootstrap: components["schemas"]["BootstrapConfigOutput"] | null;
            /**
             * Enabled
             * @default false
             */
            enabled: boolean;
            /**
             * Max Book Levels
             * @default 50
             */
            max_book_levels: number;
            /**
             * Max Deviation Bps
             * @default null
             */
            max_deviation_bps: string | null;
            /**
             * Max Own Orders
             * @default 200
             */
            max_own_orders: number;
            /**
             * Mode
             * @default strict
             * @enum {string}
             */
            mode: "strict" | "bootstrap_then_market";
            /**
             * Recovery Delay Seconds
             * @default 5
             */
            recovery_delay_seconds: string;
            /**
             * Resume Deviation Bps
             * @default null
             */
            resume_deviation_bps: string | null;
        };
        /** QuoteGuardStatus */
        QuoteGuardStatusOutput: {
            /** Book Observed At */
            book_observed_at: string | null;
            /** @default null */
            bootstrap: components["schemas"]["BootstrapGuardStatusOutput"] | null;
            /**
             * Can Admit
             * @default false
             */
            can_admit: boolean;
            /**
             * Data Quality
             * @description Known-order filtering is a bounded observation, not proof of independent fair value.
             * @enum {string}
             */
            data_quality: "known_order_filtered" | "unavailable";
            /** Detail */
            detail: string | null;
            /** Deviation Bps */
            deviation_bps: string | null;
            /** Enabled */
            enabled: boolean;
            /**
             * Evaluated At
             * Format: date-time
             */
            evaluated_at: string;
            /** Market Mid */
            market_mid: string | null;
            /**
             * Mode
             * @enum {string}
             */
            mode: "strict" | "bootstrap_then_market";
            /**
             * Qualification Pending
             * @default false
             */
            qualification_pending: boolean;
            /** Ready */
            ready: boolean;
            /** Reason Code */
            reason_code: string | null;
            /** Recovery Started At */
            recovery_started_at: string | null;
            /** Recovery Valid Samples */
            recovery_valid_samples: number;
        };
        /** QuoteSideActivity */
        QuoteSideActivityOutput: {
            /** Detail */
            detail: string;
            /**
             * @description Read-only local evidence for a missing side; null for working, idle, stale or legacy observations. Pending does not prove exchange admission.
             * @default null
             */
            diagnosis: components["schemas"]["QuoteWaitDiagnosisOutput"] | null;
            /** Order Count */
            order_count: number | null;
            /**
             * Pending Cancel Count
             * @description Current order-tracker cancellations awaiting exchange confirmation; null when unavailable or legacy.
             * @default null
             */
            pending_cancel_count: number | null;
            /**
             * Pending Create Count
             * @description Current order-tracker submissions awaiting exchange acknowledgement; null when unavailable or legacy.
             * @default null
             */
            pending_create_count: number | null;
            /**
             * Proposed Count
             * @description Last controller proposals, not exchange-accepted orders; null when outdated.
             */
            proposed_count: number | null;
            /** Reason Codes */
            reason_codes: string[];
            /**
             * State
             * @enum {string}
             */
            state: "working" | "blocked" | "pending" | "unavailable" | "idle";
        };
        /** QuoteWaitDiagnosis */
        QuoteWaitDiagnosisOutput: {
            /**
             * Error Type
             * @description Fresh proposal exception class only; never exception text or a guessed root cause.
             * @default null
             */
            error_type: string | null;
            /**
             * Next Action
             * @description English operator guidance; does not grant or change trading authority.
             */
            next_action: string;
            /**
             * Observed Seconds
             * @description Consecutive sampled time in this stage, not order age, wire latency or measured downtime. Resets on observation boundaries.
             */
            observed_seconds: number;
            /**
             * @description Spot sizing from the same proposal as the wait reason. Null for unavailable or older evidence.
             * @default null
             */
            skew_sizing: components["schemas"]["SkewSizingOutput"] | null;
            /**
             * Source
             * @enum {string}
             */
            source: "order_tracker" | "executor_event" | "controller_observation" | "unavailable";
            /**
             * Stage
             * @enum {string}
             */
            stage: "cancel_confirmation" | "submission_pending" | "executor_report" | "executor_activity" | "cooldown" | "proposal_confirmation" | "trading_conditions" | "unknown";
        };
        /** RandomSelection */
        RandomSelectionOutput: {
            /**
             * Profile Ids
             * @description Profiles available for random selection; each has equal selection probability.
             */
            profile_ids: string[];
            /**
             * Step Duration Seconds
             * @default 600
             */
            step_duration_seconds: number;
        };
        /** ReconciliationDifference */
        ReconciliationDifferenceOutput: {
            /** Exchange */
            exchange: string | null;
            /**
             * Fill Id
             * @default null
             */
            fill_id: string | null;
            /** Kind */
            kind: string;
            /** Local */
            local: string | null;
            /**
             * Order Id
             * @default null
             */
            order_id: string | null;
            /**
             * Pair
             * @default null
             */
            pair: string | null;
            /**
             * Side
             * @default null
             */
            side: string | null;
        };
        /** ReconciliationMarket */
        ReconciliationMarketOutput: {
            /** Complete */
            complete: boolean;
            /** Differences */
            differences: components["schemas"]["ReconciliationDifferenceOutput"][];
            /** Exchange Observed At */
            exchange_observed_at: string | null;
            /** Fills Checked */
            fills_checked: number;
            /** Local Observed At */
            local_observed_at: string | null;
            /**
             * Market
             * @enum {string}
             */
            market: "spot" | "perpetual";
            /** Orders Checked */
            orders_checked: number;
            /** Positions Checked */
            positions_checked: number;
            /** Reasons */
            reasons: string[];
            /**
             * State
             * @enum {string}
             */
            state: "matched" | "mismatch" | "incomplete" | "unavailable";
        };
        /** ReconciliationReceipt */
        ReconciliationReceiptOutput: {
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /**
             * Error
             * @default null
             */
            error: string | null;
            /** Id */
            id: string;
            payload: components["schemas"]["ReconciliationRequestOutput"];
            report: components["schemas"]["ReconciliationReportOutput"];
            /**
             * Session Id
             * @description MM session when the check was requested. Null without a recorded session. The comparison still covers the requested account scope.
             * @default null
             */
            session_id: string | null;
            /**
             * Status
             * @enum {string}
             */
            status: "accepted" | "applying" | "succeeded" | "failed";
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
        };
        /** ReconciliationReport */
        ReconciliationReportOutput: {
            /**
             * Finished At
             * @default null
             */
            finished_at: string | null;
            /** Markets */
            markets?: components["schemas"]["ReconciliationMarketOutput"][];
            /**
             * Scope
             * @default bot_owned_orders_and_configured_perpetual_exposure
             * @constant
             */
            scope: "bot_owned_orders_and_configured_perpetual_exposure";
            /**
             * Started At
             * @default null
             */
            started_at: string | null;
            /**
             * State
             * @default not_checked
             * @enum {string}
             */
            state: "not_checked" | "checking" | "matched" | "mismatch" | "incomplete" | "unavailable";
        };
        /** ReconciliationRequest */
        ReconciliationRequest: {
            /**
             * Lookback Seconds
             * @default 3600
             */
            lookback_seconds: number;
            /**
             * Market
             * @default all
             * @enum {string}
             */
            market: "spot" | "perpetual" | "all";
            /**
             * Max Orders
             * @default 100
             */
            max_orders: number;
            /**
             * Max Pages
             * @default 5
             */
            max_pages: number;
            /**
             * Pair
             * @default null
             */
            pair: string | null;
        };
        /** ReconciliationRequest */
        ReconciliationRequestOutput: {
            /**
             * Lookback Seconds
             * @default 3600
             */
            lookback_seconds: number;
            /**
             * Market
             * @default all
             * @enum {string}
             */
            market: "spot" | "perpetual" | "all";
            /**
             * Max Orders
             * @default 100
             */
            max_orders: number;
            /**
             * Max Pages
             * @default 5
             */
            max_pages: number;
            /**
             * Pair
             * @default null
             */
            pair: string | null;
        };
        /** ReconciliationResponse */
        ReconciliationResponseOutput: {
            /** @default null */
            check: components["schemas"]["ReconciliationReceiptOutput"] | null;
            report?: components["schemas"]["ReconciliationReportOutput"];
        };
        /** RecordedFee */
        RecordedFeeOutput: {
            /**
             * Fee Type
             * @default null
             */
            fee_type: string | null;
            /** Flat Fees */
            flat_fees?: components["schemas"]["FeeAmountOutput"][];
            /**
             * Percent
             * @default 0
             */
            percent: string;
            /**
             * Percent Token
             * @default null
             */
            percent_token: string | null;
        };
        /**
         * RecordedStartCommand
         * @description Read-only compatibility with receipts created before YAML-only commands.
         */
        RecordedStartCommandOutput: {
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            action: "start";
            /**
             * Duration Mode
             * @description Omit/null to use the YAML default mode; explicit duration_seconds without a mode selects timed. Until stopped requires YAML permission and must omit duration_seconds.
             * @default null
             */
            duration_mode: ("timed" | "until_stopped") | null;
            /**
             * Duration Seconds
             * @description Timed-session duration within YAML bounds; omit for its default. Must be absent/null for until_stopped.
             * @default null
             */
            duration_seconds: number | null;
            /**
             * Expected Catalogue Hash
             * @description Precondition from /profiles. Send it to reject an unseen YAML revision; this does not override configuration.
             * @default null
             */
            expected_catalogue_hash: string | null;
            /** Expected Version */
            expected_version: number;
            /**
             * Market Mode
             * @enum {string}
             */
            market_mode: "spot" | "perpetual" | "both";
            /**
             * Profile Id
             * @description Deployed profile ID for fixed selection, such as follow_market, sideways or follow_token. Omit for random.
             * @default null
             */
            profile_id: string | null;
            /**
             * Profile Ids
             * @default null
             */
            profile_ids: string[] | null;
            /**
             * References
             * @default null
             */
            references: components["schemas"]["ReferencePairOutput"][] | null;
            /**
             * Selection
             * @description Fixed runs one profile; random chooses timed steps from a profile pool.
             * @default fixed
             * @enum {string}
             */
            selection: "fixed" | "random";
            /**
             * Step Duration Seconds
             * @default null
             */
            step_duration_seconds: number | null;
        };
        /** RecordedSwitchCommand */
        RecordedSwitchCommandOutput: {
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            action: "switch";
            /**
             * Duration Mode
             * @description Omit/null to use the YAML default mode; explicit duration_seconds without a mode selects timed. Until stopped requires YAML permission and must omit duration_seconds.
             * @default null
             */
            duration_mode: ("timed" | "until_stopped") | null;
            /**
             * Duration Seconds
             * @description Timed-session duration within YAML bounds; omit for its default. Must be absent/null for until_stopped.
             * @default null
             */
            duration_seconds: number | null;
            /**
             * Expected Catalogue Hash
             * @description Precondition from /profiles. Send it to reject an unseen YAML revision; this does not override configuration.
             * @default null
             */
            expected_catalogue_hash: string | null;
            /** Expected Version */
            expected_version: number;
            /**
             * Market Mode
             * @enum {string}
             */
            market_mode: "spot" | "perpetual" | "both";
            /**
             * Profile Id
             * @description Deployed profile ID for fixed selection, such as follow_market, sideways or follow_token. Omit for random.
             * @default null
             */
            profile_id: string | null;
            /**
             * Profile Ids
             * @default null
             */
            profile_ids: string[] | null;
            /**
             * References
             * @default null
             */
            references: components["schemas"]["ReferencePairOutput"][] | null;
            /**
             * Selection
             * @description Fixed runs one profile; random chooses timed steps from a profile pool.
             * @default fixed
             * @enum {string}
             */
            selection: "fixed" | "random";
            /** Session Id */
            session_id: string;
            /**
             * Step Duration Seconds
             * @default null
             */
            step_duration_seconds: number | null;
        };
        /** RecoveryBlocker */
        RecoveryBlockerOutput: {
            /** Code */
            code: string;
            /** Detail */
            detail: string;
            /** Next Action */
            next_action: string;
        };
        /** RecoveryCheckRequest */
        RecoveryCheckRequest: {
            /** Expected Version */
            expected_version: number;
            /**
             * Uncertain Order Id
             * @description Exact client order ID for reviewing one expired uncertain OKX Spot order on a stopped session.
             */
            uncertain_order_id?: string | null;
            /**
             * Uncertain Order Ids
             * @description Complete batch of distinct expired uncertain OKX Spot client order IDs on a stopped session.
             */
            uncertain_order_ids?: string[] | null;
        };
        /** RecoveryOperation */
        RecoveryOperationOutput: {
            /**
             * Action
             * @enum {string}
             */
            action: "recovery_check" | "recovery_reset" | "drawdown_rearm_check" | "drawdown_rearm";
            /** Blockers */
            blockers?: components["schemas"]["RecoveryBlockerOutput"][];
            /** Can Recover */
            can_recover: boolean;
            /**
             * Confirmation Token
             * @default null
             */
            confirmation_token: string | null;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Detail */
            detail: string;
            /**
             * Expires At
             * @default null
             */
            expires_at: string | null;
            /** Id */
            id: string;
            /** Label */
            label: string;
            /** Proposed Changes */
            proposed_changes?: components["schemas"]["RecoveryPositionRepairOutput"][];
            /** Proposed Order Changes */
            proposed_order_changes?: components["schemas"]["RecoveryOrderRepairOutput"][];
            proposed_uncertain_order?: components["schemas"]["RecoveryUncertainOrderRepairOutput"] | null;
            /** Proposed Uncertain Orders */
            proposed_uncertain_orders?: components["schemas"]["RecoveryUncertainOrderRepairOutput"][];
            /** Repaired Orders */
            repaired_orders?: components["schemas"]["RecoveryOrderRepairOutput"][];
            /** Repaired Positions */
            repaired_positions?: components["schemas"]["RecoveryPositionRepairOutput"][];
            repaired_uncertain_order?: components["schemas"]["RecoveryUncertainOrderRepairOutput"] | null;
            /** Repaired Uncertain Orders */
            repaired_uncertain_orders?: components["schemas"]["RecoveryUncertainOrderRepairOutput"][];
            /** Stage */
            stage: string;
            /**
             * Status
             * @enum {string}
             */
            status: "accepted" | "applying" | "succeeded" | "failed";
            /**
             * Trading State
             * @default stopped
             * @constant
             */
            trading_state: "stopped";
            /**
             * Updated At
             * Format: date-time
             */
            updated_at: string;
            /** Verification */
            verification?: {
                [key: string]: unknown;
            };
        };
        /** RecoveryOrderMetadata */
        RecoveryOrderMetadataOutput: {
            /**
             * Attempt State
             * @enum {string}
             */
            attempt_state: "acknowledged" | "uncertain" | "terminal" | "prepared" | "rejected";
            /**
             * Status
             * @enum {string}
             */
            status: "BuyOrderCreated" | "SellOrderCreated" | "OrderCancelled" | "PendingBuy" | "PendingSell" | "OrderFailure";
            /** Tracked */
            tracked: boolean;
        };
        /** RecoveryOrderRepair */
        RecoveryOrderRepairOutput: {
            after: components["schemas"]["RecoveryOrderMetadataOutput"];
            /** Amount */
            amount: string;
            before: components["schemas"]["RecoveryOrderMetadataOutput"];
            /**
             * Connector
             * @enum {string}
             */
            connector: "okx" | "okx_perpetual";
            /**
             * Evidence
             * @enum {string}
             */
            evidence: "native_canceled_zero_fill" | "recorded_cancel_zero_fill" | "prepared_no_transport";
            /** Exchange Order Id */
            exchange_order_id: string | null;
            /** Id */
            id: string;
            /** Pair */
            pair: string;
            /**
             * Position
             * @enum {string}
             */
            position: "NIL" | "OPEN" | "CLOSE";
            /** Price */
            price: string;
            /**
             * Side
             * @enum {string}
             */
            side: "BUY" | "SELL";
            /**
             * Terminal Timestamp
             * @description Native cancellation or last local unsent update timestamp in epoch milliseconds.
             */
            terminal_timestamp: number;
        };
        /** RecoveryOverview */
        RecoveryOverviewOutput: {
            /** Blockers */
            blockers: components["schemas"]["RecoveryBlockerOutput"][];
            /** @default null */
            cause: components["schemas"]["HaltCauseOutput"] | null;
            /** Check Available */
            check_available: boolean;
            /** Control Version */
            control_version: number;
            /** Halted */
            halted: boolean;
            /** @default null */
            operation: components["schemas"]["RecoveryOperationOutput"] | null;
            /** Reset Available */
            reset_available: boolean;
        };
        /** RecoveryPositionRepair */
        RecoveryPositionRepairOutput: {
            after: components["schemas"]["RecoveryPositionValuesOutput"];
            before: components["schemas"]["RecoveryPositionValuesOutput"];
            /**
             * Connector
             * @enum {string}
             */
            connector: "okx" | "okx_perpetual";
            /** Controller Id */
            controller_id: string;
            /** Id */
            id: string;
            /** Pair */
            pair: string;
            /**
             * Valuation Basis
             * @constant
             */
            valuation_basis: "reconstructed_average_entry_not_live_pnl";
        };
        /** RecoveryPositionValues */
        RecoveryPositionValuesOutput: {
            /** Amount */
            amount: string;
            /** Breakeven Price */
            breakeven_price: string;
            /** Cum Fees Quote */
            cum_fees_quote: string;
            /** Realized Pnl Quote */
            realized_pnl_quote: string;
            /**
             * Side
             * @enum {string}
             */
            side: "BUY" | "SELL";
            /** Unrealized Pnl Quote */
            unrealized_pnl_quote: string;
            /** Volume Traded Quote */
            volume_traded_quote: string;
        };
        /** RecoveryResetRequest */
        RecoveryResetRequest: {
            /** Check Id */
            check_id: string;
            /**
             * Confirm Order Changes
             * @description True after reviewing proposed_order_changes, proposed_uncertain_order, proposed_uncertain_orders or pending fill application.
             * @default false
             */
            confirm_order_changes: boolean;
            /** Confirmation Token */
            confirmation_token: string;
            /** Expected Version */
            expected_version: number;
            /**
             * Uncertain Order Id
             * @description Exact client order ID for reviewing one expired uncertain OKX Spot order on a stopped session.
             */
            uncertain_order_id?: string | null;
            /**
             * Uncertain Order Ids
             * @description Complete batch of distinct expired uncertain OKX Spot client order IDs on a stopped session.
             */
            uncertain_order_ids?: string[] | null;
        };
        /** RecoverySummary */
        RecoverySummaryOutput: {
            /** @default null */
            cause: components["schemas"]["HaltCauseOutput"] | null;
            /**
             * Check Available
             * @default false
             */
            check_available: boolean;
            /** Detail */
            detail: string;
            /** Halted */
            halted: boolean;
            /**
             * Next Action
             * @enum {string}
             */
            next_action: "none" | "contact_support" | "check_recovery" | "wait";
            /** Pending Mutations */
            pending_mutations: boolean;
            /**
             * Reset Available
             * @default false
             */
            reset_available: boolean;
            /**
             * Status Url
             * @default /api/v1/admin/recovery
             */
            status_url: string;
        };
        /** RecoveryUncertainOrderRepair */
        RecoveryUncertainOrderRepairOutput: {
            /**
             * After
             * @constant
             */
            after: "OrderFailure";
            /** Amount */
            amount: string;
            /**
             * Before
             * @enum {string}
             */
            before: "PendingBuy" | "PendingSell";
            /**
             * Connector
             * @constant
             */
            connector: "okx";
            /**
             * Deadline Ms
             * @description Original authenticated request deadline in epoch milliseconds.
             */
            deadline_ms: number;
            /**
             * Evidence
             * @constant
             */
            evidence: "expired_submission_and_reconciled_exchange";
            /** Id */
            id: string;
            /** Pair */
            pair: string;
            /** Price */
            price: string;
            /**
             * Side
             * @enum {string}
             */
            side: "BUY" | "SELL";
        };
        /** ReferenceAnchors */
        ReferenceAnchorsOutput: {
            /** Life */
            life: string;
            /** Sources */
            sources: {
                [key: string]: string;
            };
        };
        /** ReferencePair */
        ReferencePairOutput: {
            /** Pair */
            pair: string;
            /** Weight */
            weight: string;
        };
        /** ReferencePairsResponse */
        ReferencePairsResponseOutput: {
            /**
             * Connector
             * @default okx
             * @constant
             */
            connector: "okx";
            /** Items */
            items: string[];
            /** Next After */
            next_after: string | null;
            /** Observed At */
            observed_at: string | null;
            /**
             * Price Source
             * @default spot_order_book_midpoint
             * @constant
             */
            price_source: "spot_order_book_midpoint";
            /** Stale */
            stale: boolean;
        };
        /** RuntimeIdentity */
        RuntimeIdentityOutput: {
            /**
             * Basis
             * @default process_configuration
             * @constant
             */
            basis: "process_configuration";
            /**
             * Revision
             * @default null
             */
            revision: string | null;
            /**
             * Trading Environment
             * @enum {string}
             */
            trading_environment: "live" | "demo" | "unknown";
        };
        /** RuntimeIncident */
        RuntimeIncident: {
            /**
             * Active Fallback
             * @default null
             */
            active_fallback: string | null;
            /**
             * Detail
             * @default null
             */
            detail: string | null;
            /**
             * First Seen At
             * Format: date-time
             */
            first_seen_at: string;
            /**
             * Last Healthy At
             * @default null
             */
            last_healthy_at: string | null;
            /**
             * Last Seen At
             * Format: date-time
             */
            last_seen_at: string;
            /**
             * Next Retry At
             * @default null
             */
            next_retry_at: string | null;
            /** Operator Action Required */
            operator_action_required: boolean;
            /** Reason Code */
            reason_code: string;
            /** Retry Count */
            retry_count: number;
            /** Scope */
            scope: string;
            /**
             * Severity
             * @enum {string}
             */
            severity: "warning" | "error";
        };
        /** RuntimeIncident */
        RuntimeIncidentOutput: {
            /**
             * Active Fallback
             * @default null
             */
            active_fallback: string | null;
            /**
             * Detail
             * @default null
             */
            detail: string | null;
            /**
             * First Seen At
             * Format: date-time
             */
            first_seen_at: string;
            /**
             * Last Healthy At
             * @default null
             */
            last_healthy_at: string | null;
            /**
             * Last Seen At
             * Format: date-time
             */
            last_seen_at: string;
            /**
             * Next Retry At
             * @default null
             */
            next_retry_at: string | null;
            /** Operator Action Required */
            operator_action_required: boolean;
            /** Reason Code */
            reason_code: string;
            /** Retry Count */
            retry_count: number;
            /** Scope */
            scope: string;
            /**
             * Severity
             * @enum {string}
             */
            severity: "warning" | "error";
        };
        /** ServiceStatus */
        ServiceStatus: {
            /** Incidents */
            incidents?: components["schemas"]["RuntimeIncident"][];
            /**
             * Observed At
             * @default null
             */
            observed_at: string | null;
            /**
             * Observer Age Seconds
             * @default null
             */
            observer_age_seconds: number | null;
            /** Persisted State Available */
            persisted_state_available: boolean;
            /** Phase */
            phase: string;
            /**
             * Reason Code
             * @default null
             */
            reason_code: string | null;
            /**
             * Stale
             * @default false
             */
            stale: boolean;
            /**
             * State Source
             * @enum {string}
             */
            state_source: "postgres" | "process";
        };
        /** ServiceStatus */
        ServiceStatusOutput: {
            /** Incidents */
            incidents?: components["schemas"]["RuntimeIncidentOutput"][];
            /**
             * Observed At
             * @default null
             */
            observed_at: string | null;
            /**
             * Observer Age Seconds
             * @default null
             */
            observer_age_seconds: number | null;
            /** Persisted State Available */
            persisted_state_available: boolean;
            /** Phase */
            phase: string;
            /**
             * Reason Code
             * @default null
             */
            reason_code: string | null;
            /**
             * Stale
             * @default false
             */
            stale: boolean;
            /**
             * State Source
             * @enum {string}
             */
            state_source: "postgres" | "process";
        };
        /** SessionConfigurationResponse */
        SessionConfigurationResponseOutput: {
            catalogue: components["schemas"]["MMProfilesConfigOutput"];
            /** Catalogue Hash */
            catalogue_hash: string;
            /** Config Hash */
            config_hash: string;
            configuration_policy?: components["schemas"]["ConfigurationPolicyOutput"];
            /** Legacy Overrides */
            legacy_overrides: string[];
            /**
             * Profile Context
             * @enum {string}
             */
            profile_context: "current" | "at_creation";
            /** Profile Id */
            profile_id: string;
            /**
             * Recovery Next Session Id
             * @default null
             */
            recovery_next_session_id: string | null;
            /**
             * Recovery Previous Session Id
             * @default null
             */
            recovery_previous_session_id: string | null;
            request: components["schemas"]["MMSessionRequestOutput"];
            /** Session Id */
            session_id: string;
            /**
             * Source
             * @enum {string}
             */
            source: "current_session" | "session_created_event";
            /**
             * Started By Recovery
             * @default false
             */
            started_by_recovery: boolean;
            /**
             * Stopped By Recovery
             * @default false
             */
            stopped_by_recovery: boolean;
        };
        /** SessionState */
        SessionStateOutput: {
            /** Anchors */
            anchors: {
                [key: string]: components["schemas"]["ReferenceAnchorsOutput"];
            };
            /** Config Hash */
            config_hash: string;
            /** Expires At */
            expires_at: string | null;
            /** Generation */
            generation: number;
            /** Id */
            id: string;
            /** Profile Id */
            profile_id: string;
            request: components["schemas"]["MMSessionRequestOutput"];
            /** Started At */
            started_at: string | null;
            /**
             * Status
             * @enum {string}
             */
            status: "preparing" | "running" | "stopping" | "stopped" | "expired";
            /** Step Expires At */
            step_expires_at: string | null;
            /** Step Index */
            step_index: number;
        };
        /** SessionSummary */
        SessionSummaryOutput: {
            /** Config Hash */
            config_hash: string;
            /** Configuration Url */
            configuration_url: string;
            /**
             * Created At
             * Format: date-time
             */
            created_at: string;
            /** Events Url */
            events_url: string;
            /** Id */
            id: string;
            /** Is Current */
            is_current: boolean;
            /**
             * Last Event At
             * Format: date-time
             */
            last_event_at: string;
            /** Profile Id */
            profile_id: string;
            /**
             * Recovery Next Session Id
             * @default null
             */
            recovery_next_session_id: string | null;
            /**
             * Recovery Previous Session Id
             * @default null
             */
            recovery_previous_session_id: string | null;
            request: components["schemas"]["MMSessionRequestOutput"];
            /**
             * Started By Recovery
             * @default false
             */
            started_by_recovery: boolean;
            /**
             * State Source
             * @enum {string}
             */
            state_source: "current_session" | "last_recorded_transition";
            /**
             * Status
             * @enum {string}
             */
            status: "preparing" | "running" | "stopping" | "stopped" | "expired" | "replaced" | "unknown";
            /**
             * Stopped By Recovery
             * @default false
             */
            stopped_by_recovery: boolean;
        };
        /** SessionsPage */
        SessionsPageOutput: {
            /**
             * Coverage
             * @description Legacy sessions without a creation event may be absent. This is not historical quote coverage.
             * @constant
             */
            coverage: "recorded_session_creations";
            /** Current Session Id */
            current_session_id: string | null;
            /** Items */
            items: components["schemas"]["SessionSummaryOutput"][];
            /** Next Cursor */
            next_cursor: string | null;
        };
        /** SidewaysRange */
        SidewaysRangeOutput: {
            /** Lower Price */
            lower_price: string;
            /** Resume Lower Price */
            resume_lower_price: string;
            /** Resume Upper Price */
            resume_upper_price: string;
            /** Upper Price */
            upper_price: string;
        };
        /** SkewSizing */
        SkewSizingOutput: {
            /**
             * Budget Quote
             * @description Whole-side quote allocation after inventory skew and budget scaling, before floor transfers or reservations.
             */
            budget_quote: string;
            /**
             * Minimum Base
             * @description Minimum order quantity in the base asset at this price.
             */
            minimum_base: string;
            /**
             * Minimum Quote
             * @description Smallest lot-rounded order notional across evaluated rejected prices, excluding fees.
             */
            minimum_quote: string;
            /**
             * Price
             * @description Evaluated order price for this minimum.
             */
            price: string;
        };
        /** SpotOutflowBinding */
        SpotOutflowBindingOutput: {
            /** Account Id */
            account_id: string;
            /**
             * Environment
             * @enum {string}
             */
            environment: "live" | "demo";
            /** Trading Pair */
            trading_pair: string;
        };
        /** SpotOutflowConfig */
        SpotOutflowConfigOutput: {
            /**
             * Buy Limit Enabled
             * @description Initial rolling USDT BUY limit and pacing. Omitted on legacy enabled policies. Existing accounts keep the saved switch.
             */
            buy_limit_enabled?: boolean;
            /** Fee Allowance Rate */
            fee_allowance_rate: string;
            /** Max Net Outflow Quote */
            max_net_outflow_quote: string;
            /** Window Seconds */
            window_seconds: number;
        };
        /** SpotOutflowConfirmation */
        SpotOutflowConfirmation: {
            /**
             * Buy Limit
             * @description Switch only the rolling USDT Spot BUY limit and pacing. Omit to review a deployed amount change.
             * @enum {string}
             */
            buy_limit?: "enable" | "disable";
            /**
             * Confirm
             * @description Must be true to apply the reviewed Spot BUY limit change.
             */
            confirm: boolean;
            /**
             * Environment
             * @enum {string}
             */
            environment: "demo" | "live";
            /** Expected Catalogue Hash */
            expected_catalogue_hash: string;
            /** Expected Version */
            expected_version: number;
            /** Limit Quote */
            limit_quote: string;
            /** Previous Limit Quote */
            previous_limit_quote: string;
            /** Review Id */
            review_id: string;
            /** Trading Pair */
            trading_pair: string;
            /** Window Seconds */
            window_seconds: number;
        };
        /** SpotOutflowPolicy */
        SpotOutflowPolicyOutput: {
            /** Fee Allowance Rate */
            fee_allowance_rate: string;
            /** Max Net Outflow Quote */
            max_net_outflow_quote: string;
            /** Trading Pair */
            trading_pair: string;
            /** Window Seconds */
            window_seconds: number;
        };
        /** SpotOutflowReceipt */
        SpotOutflowReceiptOutput: {
            /**
             * Buy Limit
             * @description Switch only the rolling USDT Spot BUY limit and pacing. Omit to review a deployed amount change.
             * @enum {string}
             */
            buy_limit?: "enable" | "disable";
            /** Effective Version */
            effective_version: number;
            /**
             * Environment
             * @enum {string}
             */
            environment: "demo" | "live";
            /** Expected Catalogue Hash */
            expected_catalogue_hash: string;
            /** Expected Version */
            expected_version: number;
            /** Id */
            id: string;
            /** Limit Quote */
            limit_quote: string;
            /** Previous Limit Quote */
            previous_limit_quote: string;
            /** Review Id */
            review_id: string;
            /** Trading Pair */
            trading_pair: string;
            /** Window Seconds */
            window_seconds: number;
        };
        /** SpotOutflowReview */
        SpotOutflowReviewOutput: {
            /**
             * Buy Limit
             * @description Switch only the rolling USDT Spot BUY limit and pacing. Omit to review a deployed amount change.
             * @enum {string}
             */
            buy_limit?: "enable" | "disable";
            /**
             * Environment
             * @enum {string}
             */
            environment: "demo" | "live";
            /** Expected Catalogue Hash */
            expected_catalogue_hash: string;
            /** Expected Version */
            expected_version: number;
            /** Limit Quote */
            limit_quote: string;
            /** Previous Limit Quote */
            previous_limit_quote: string;
            /** Review Id */
            review_id: string;
            /** Trading Pair */
            trading_pair: string;
            /** Window Seconds */
            window_seconds: number;
        };
        /** SpotOutflowStatus */
        SpotOutflowStatusOutput: {
            binding: components["schemas"]["SpotOutflowBindingOutput"] | null;
            /** Buy Allowed */
            buy_allowed: boolean;
            /**
             * Buy Limit Enabled
             * @description Whether the rolling USDT Spot BUY ceiling and its pacing are enforced.
             * @default true
             */
            buy_limit_enabled: boolean;
            /** Coverage Start Ms */
            coverage_start_ms: number | null;
            /** Fill Count */
            fill_count: number;
            /**
             * Last Buy Denial
             * @default null
             */
            last_buy_denial: string | null;
            /**
             * Next Buy At Ms
             * @default null
             */
            next_buy_at_ms: number | null;
            /**
             * Next Buy Required Quote
             * @default null
             */
            next_buy_required_quote: string | null;
            /** Non Usdt Fees */
            non_usdt_fees: {
                [key: string]: string;
            };
            /** Observed At */
            observed_at: string | null;
            /**
             * Pacing Limit Quote
             * @default null
             */
            pacing_limit_quote: string | null;
            /**
             * Pacing Window Ms
             * @default null
             */
            pacing_window_ms: number | null;
            /**
             * Pending Terminal Orders
             * @default 0
             */
            pending_terminal_orders: number;
            policy: components["schemas"]["SpotOutflowPolicyOutput"];
            /** Ready */
            ready: boolean;
            /** Reason Code */
            reason_code: string | null;
            /** Recorded Net Outflow Quote */
            recorded_net_outflow_quote: string | null;
            /** Remaining Quote */
            remaining_quote: string | null;
            /** Reserved Quote */
            reserved_quote: string | null;
            /** Stale */
            stale: boolean;
            /** Window End Ms */
            window_end_ms: number | null;
            /** Window Start Ms */
            window_start_ms: number | null;
        };
        /** SpreadPolicyConfig */
        SpreadPolicyConfigOutput: {
            /**
             * Fee Floor
             * @default false
             */
            fee_floor: boolean;
            volatility?: components["schemas"]["VolatilitySpreadConfigOutput"];
        };
        /** SpreadPolicyStatus */
        SpreadPolicyStatusOutput: {
            /** Buy Spreads */
            buy_spreads: string[];
            /** Completed At */
            completed_at: string | null;
            /** @default null */
            defense: components["schemas"]["VolatilityDefenseStatusOutput"] | null;
            /** Enabled */
            enabled: boolean;
            /** Fee Floor */
            fee_floor: boolean;
            /** Multiplier */
            multiplier: string | null;
            /**
             * Raw Natr
             * @description Fresh completed-candle NATR as a fraction, before multiplier clamping; null when unavailable.
             * @default null
             */
            raw_natr: string | null;
            /** Sell Spreads */
            sell_spreads: string[];
            /**
             * Stale
             * @default false
             */
            stale: boolean;
            /**
             * State
             * @enum {string}
             */
            state: "disabled" | "static" | "dynamic" | "static_fallback" | "waiting";
            /** Valid Until */
            valid_until: string | null;
        };
        /** StartCommand */
        StartCommand: {
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            action: "start";
            /**
             * Duration Mode
             * @description Omit/null to use the YAML default mode; explicit duration_seconds without a mode selects timed. Until stopped requires YAML permission and must omit duration_seconds.
             * @default null
             */
            duration_mode: ("timed" | "until_stopped") | null;
            /**
             * Duration Seconds
             * @description Timed-session duration within YAML bounds; omit for its default. Must be absent/null for until_stopped.
             * @default null
             */
            duration_seconds: number | null;
            /**
             * Expected Catalogue Hash
             * @description Precondition from /profiles. Send it to reject an unseen YAML revision; this does not override configuration.
             * @default null
             */
            expected_catalogue_hash: string | null;
            /** Expected Version */
            expected_version: number;
            /**
             * Market Mode
             * @enum {string}
             */
            market_mode: "spot" | "perpetual" | "both";
            /**
             * Profile Id
             * @description Deployed profile ID for fixed selection, such as follow_market, sideways or follow_token. Omit for random.
             * @default null
             */
            profile_id: string | null;
            /**
             * Selection
             * @description Fixed runs one profile; random chooses timed steps from a profile pool.
             * @default fixed
             * @enum {string}
             */
            selection: "fixed" | "random";
        };
        /** StatusResponse */
        StatusResponseOutput: {
            /** Acknowledged Version */
            acknowledged_version: number;
            /** Actions */
            actions?: {
                [key: string]: components["schemas"]["ActionAvailabilityOutput"];
            };
            /** @default null */
            automatic_recovery: components["schemas"]["AutomaticRecoveryStatusOutput"] | null;
            /** Bot Id */
            bot_id: string;
            /** Control Version */
            control_version: number;
            /**
             * Desired State
             * @enum {string}
             */
            desired_state: "running" | "stopped";
            /** @default null */
            drawdown: components["schemas"]["DrawdownStatusOutput"] | null;
            /**
             * Error
             * @default null
             */
            error: string | null;
            /** @default null */
            funding_sync: components["schemas"]["FundingSyncStatusOutput"] | null;
            /** Heartbeat Age Seconds */
            heartbeat_age_seconds: number | null;
            /** Markets */
            markets?: components["schemas"]["MarketReadinessOutput"][];
            /** @default null */
            observation: components["schemas"]["ObservationStatusOutput"] | null;
            /** @default null */
            observed_session: components["schemas"]["SessionStateOutput"] | null;
            /** @default null */
            operator: components["schemas"]["OperatorStatusOutput"] | null;
            /**
             * @description An active scoped Stop-to-Start attempt on this API process for the reported session.
             * @default null
             */
            order_recovery_supervisor: components["schemas"]["OrderRecoverySupervisorStatusOutput"] | null;
            /**
             * @description Optional account/session reporting observations. Null if projection is unavailable; individual missing metrics remain null. Never controls trading.
             * @default null
             */
            overview: components["schemas"]["OverviewSupplementOutput"] | null;
            /** Owner Available */
            owner_available: boolean;
            /** @default null */
            owner_identity: components["schemas"]["RuntimeIdentityOutput"] | null;
            /** Phase */
            phase: string;
            /** @default null */
            process_identity: components["schemas"]["RuntimeIdentityOutput"] | null;
            /** Quote Activity */
            quote_activity?: {
                [key: string]: components["schemas"]["QuoteActivityOutput"];
            };
            /** @default null */
            recovery: components["schemas"]["RecoverySummaryOutput"] | null;
            /** Running */
            running: boolean;
            /**
             * Server Time
             * @default null
             */
            server_time: string | null;
            /** @default null */
            service: components["schemas"]["ServiceStatusOutput"] | null;
            /** @default null */
            session: components["schemas"]["SessionStateOutput"] | null;
            /**
             * Session Configuration Url
             * @default null
             */
            session_configuration_url: string | null;
            /** @default null */
            spot_outflow: components["schemas"]["SpotOutflowStatusOutput"] | null;
            /**
             * Time Remaining Seconds
             * @default null
             */
            time_remaining_seconds: number | null;
        };
        /** StopCommand */
        StopCommand: {
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            action: "stop";
            /** Expected Version */
            expected_version: number;
            /** Session Id */
            session_id: string;
        };
        /** StopCommand */
        StopCommandOutput: {
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            action: "stop";
            /** Expected Version */
            expected_version: number;
            /** Session Id */
            session_id: string;
        };
        /** SubmissionPage */
        SubmissionPageOutput: {
            /** Discontinuity */
            discontinuity: boolean;
            /** Has More */
            has_more: boolean;
            /** Items */
            items: components["schemas"]["SubmissionRecordOutput"][];
            /** Next Cursor */
            next_cursor: string;
        };
        /** SubmissionRecord */
        SubmissionRecordOutput: {
            /** Message */
            message: string;
            /** Owner Generation */
            owner_generation: number;
            /** Owner Uuid */
            owner_uuid: string;
            /** Revision */
            revision: string;
            /** Session Id */
            session_id: string | null;
        };
        /** SwitchCommand */
        SwitchCommand: {
            /**
             * @description discriminator enum property added by openapi-typescript
             * @enum {string}
             */
            action: "switch";
            /**
             * Duration Mode
             * @description Omit/null to use the YAML default mode; explicit duration_seconds without a mode selects timed. Until stopped requires YAML permission and must omit duration_seconds.
             * @default null
             */
            duration_mode: ("timed" | "until_stopped") | null;
            /**
             * Duration Seconds
             * @description Timed-session duration within YAML bounds; omit for its default. Must be absent/null for until_stopped.
             * @default null
             */
            duration_seconds: number | null;
            /**
             * Expected Catalogue Hash
             * @description Precondition from /profiles. Send it to reject an unseen YAML revision; this does not override configuration.
             * @default null
             */
            expected_catalogue_hash: string | null;
            /** Expected Version */
            expected_version: number;
            /**
             * Market Mode
             * @enum {string}
             */
            market_mode: "spot" | "perpetual" | "both";
            /**
             * Profile Id
             * @description Deployed profile ID for fixed selection, such as follow_market, sideways or follow_token. Omit for random.
             * @default null
             */
            profile_id: string | null;
            /**
             * Selection
             * @description Fixed runs one profile; random chooses timed steps from a profile pool.
             * @default fixed
             * @enum {string}
             */
            selection: "fixed" | "random";
            /** Session Id */
            session_id: string;
        };
        /**
         * TradeType
         * @enum {integer}
         */
        TradeTypeOutput: 1 | 2 | 3;
        /** TrailingStop */
        TrailingStopOutput: {
            /** Activation Price */
            activation_price: string;
            /** Trailing Delta */
            trailing_delta: string;
        };
        /** VolatilityDefenseConfig */
        VolatilityDefenseConfigOutput: {
            /** Recovery Seconds */
            recovery_seconds: number;
            /** Reduce At Natr */
            reduce_at_natr: string;
            /** Reduced Size Factor */
            reduced_size_factor: string;
            /** Resume Below Natr */
            resume_below_natr: string;
            /** Stop At Natr */
            stop_at_natr: string;
        };
        /** VolatilityDefenseStatus */
        VolatilityDefenseStatusOutput: {
            /**
             * Automatic Recovery Expected
             * @description Conditional on fresh data and the existing session/ownership/risk gates. Not an ETA or a HALT reset.
             */
            automatic_recovery_expected: boolean;
            /**
             * Cancellation Pending
             * @description Executor cancellation/retirement pending; not proof that all exchange orders have been removed. Null when observation is stale.
             */
            cancellation_pending: boolean | null;
            /** Effective Allocation Quote */
            effective_allocation_quote: string;
            /**
             * Evaluated At
             * Format: date-time
             */
            evaluated_at: string;
            /** Label */
            label: string;
            /** Next Action */
            next_action: string;
            /** Paused Latch Persisted */
            paused_latch_persisted: boolean | null;
            /** Reason Code */
            reason_code: string | null;
            /** Recovery Elapsed Seconds */
            recovery_elapsed_seconds: number;
            /** Recovery Samples */
            recovery_samples: number;
            /** Size Factor */
            size_factor: string;
            /**
             * State
             * @enum {string}
             */
            state: "normal" | "reduced" | "paused" | "waiting" | "static_fallback" | "checkpoint_pending" | "unavailable";
        };
        /** VolatilitySpreadConfig */
        VolatilitySpreadConfigOutput: {
            /** @default null */
            defense: components["schemas"]["VolatilityDefenseConfigOutput"] | null;
            /**
             * Enabled
             * @default false
             */
            enabled: boolean;
            /**
             * Fallback Buy Spreads
             * @default null
             */
            fallback_buy_spreads: string[] | null;
            /**
             * Fallback Sell Spreads
             * @default null
             */
            fallback_sell_spreads: string[] | null;
            /**
             * Interval
             * @default 1m
             * @enum {string}
             */
            interval: "1s" | "1m" | "3m" | "5m" | "15m" | "30m" | "1h";
            /**
             * Length
             * @default 14
             */
            length: number;
            /**
             * Max Age Seconds
             * @default 120
             */
            max_age_seconds: number;
            /**
             * Max Multiplier
             * @default 3
             */
            max_multiplier: string;
            /**
             * Min Multiplier
             * @default 0.5
             */
            min_multiplier: string;
            /**
             * On Unavailable
             * @default wait
             * @enum {string}
             */
            on_unavailable: "static" | "wait";
            /**
             * Target Natr
             * @default 0.01
             */
            target_natr: string;
        };
    };
    responses: never;
    parameters: never;
    requestBodies: never;
    headers: never;
    pathItems: never;
}
export type $defs = Record<string, never>;
export interface operations {
    listAdminAccounts: {
        parameters: {
            query?: {
                limit?: number;
                cursor?: string | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AccountsPageOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    addAdminAccount: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AddAccountRequest"];
            };
        };
        responses: {
            /** @description Success */
            201: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AccountResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    changeAdminAccount: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                account_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ChangeAccountRequest"];
            };
        };
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AccountResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getAdminBootstrap: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["BootstrapResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    adminLogin: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PrincipalResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getAdminIdentity: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PrincipalResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getAdminAudit: {
        parameters: {
            query?: {
                limit?: number;
                cursor?: string | null;
                from_time?: string | null;
                to_time?: string | null;
                actor_id?: string | null;
                action?: string | null;
                outcome?: string | null;
                target_id?: string | null;
                operation_id?: string | null;
                exchange?: string | null;
                connector?: string | null;
                environment?: string | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AuditPageOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getBalances: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["BalancesResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getBalanceChanges: {
        parameters: {
            query?: {
                period?: "days" | "session";
                from?: string | null;
                to?: string | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["BalanceChangesResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    listCommands: {
        parameters: {
            query?: {
                limit?: number;
                cursor?: string | null;
                action?: ("start" | "switch" | "stop") | null;
                status?: ("accepted" | "applying" | "succeeded" | "failed" | "superseded") | null;
                session_id?: string | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CommandsPageOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    submitCommand: {
        parameters: {
            query?: never;
            header: {
                /** @description Stable retry identity; reuse only for the identical request body */
                "Idempotency-Key": string;
            };
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["StartCommand"] | components["schemas"]["SwitchCommand"] | components["schemas"]["StopCommand"];
            };
        };
        responses: {
            /** @description Accepted; poll command result */
            202: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CommandResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getCommand: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                command_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CommandResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    listCredentialInputs: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CredentialCatalogueOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getCredentialOperation: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                operation_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CredentialReceiptOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    retryCredentialCleanup: {
        parameters: {
            query?: never;
            header: {
                /** @description Stable retry identity; reuse only for the identical request body */
                "Idempotency-Key": string;
            };
            path: {
                operation_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["CredentialRetryRequest"];
            };
        };
        responses: {
            /** @description Accepted; poll command result */
            202: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CredentialReceiptOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getExchangeCredentialStatus: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                exchange: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ExchangeCredentialStatusOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    setExchangeCredentials: {
        parameters: {
            query?: never;
            header: {
                /** @description Stable retry identity; reuse only for the identical request body */
                "Idempotency-Key": string;
            };
            path: {
                connector: string;
                exchange: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["CredentialSetRequest"];
            };
        };
        responses: {
            /** @description Accepted; poll command result */
            202: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CredentialReceiptOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    repairCleanupCredentials: {
        parameters: {
            query?: never;
            header: {
                /** @description Stable retry identity; reuse only for the identical request body */
                "Idempotency-Key": string;
            };
            path: {
                connector: string;
                exchange: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["CredentialCleanupKeyRequest"];
            };
        };
        responses: {
            /** @description Accepted; poll command result */
            202: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CredentialReceiptOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    disconnectExchangeCredentials: {
        parameters: {
            query?: never;
            header: {
                /** @description Stable retry identity; reuse only for the identical request body */
                "Idempotency-Key": string;
            };
            path: {
                connector: string;
                exchange: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["CredentialDisconnectRequest"];
            };
        };
        responses: {
            /** @description Accepted; poll command result */
            202: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["CredentialReceiptOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getSubmissionTimings: {
        parameters: {
            query?: {
                cursor?: string | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SubmissionPageOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getSwaggerUI: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "text/html": string;
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getSwaggerAsset: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                asset: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/octet-stream": string;
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    listFills: {
        parameters: {
            query?: {
                market?: "spot" | "perpetual" | "all";
                pair?: string | null;
                from?: string | null;
                to?: string | null;
                limit?: number;
                cursor?: string | null;
                order_id?: string | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["FillsPageOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getOpenAPI: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: unknown;
                    };
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    listOrders: {
        parameters: {
            query?: {
                market?: "spot" | "perpetual" | "all";
                pair?: string | null;
                from?: string | null;
                to?: string | null;
                limit?: number;
                cursor?: string | null;
                state?: "open" | "closed" | "all";
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["OrdersPageOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getOrder: {
        parameters: {
            query?: {
                timeline_limit?: number;
            };
            header?: never;
            path: {
                order_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["OrderDetailOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getPerformance: {
        parameters: {
            query?: {
                market?: "spot" | "perpetual" | "all";
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PerformanceResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getPositions: {
        parameters: {
            query?: {
                market?: "spot" | "perpetual" | "all";
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["PositionsResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    listProfiles: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProfilesResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getReconciliation: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ReconciliationResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    requestReconciliation: {
        parameters: {
            query?: never;
            header: {
                /** @description Stable retry identity; reuse only for the identical request body */
                "Idempotency-Key": string;
            };
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ReconciliationRequest"];
            };
        };
        responses: {
            /** @description Accepted; poll command result */
            202: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ReconciliationReceiptOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getReconciliationById: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                check_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ReconciliationReceiptOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getRecovery: {
        parameters: {
            query?: {
                uncertain_order_id?: string | null;
                uncertain_order_ids?: string | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RecoveryOverviewOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    checkRecovery: {
        parameters: {
            query?: never;
            header: {
                /** @description Stable retry identity; reuse only for the identical request body */
                "Idempotency-Key": string;
            };
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["RecoveryCheckRequest"];
            };
        };
        responses: {
            /** @description Accepted; poll command result */
            202: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RecoveryOperationOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getRecoveryOperation: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                operation_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RecoveryOperationOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    resetRecovery: {
        parameters: {
            query?: never;
            header: {
                /** @description Stable retry identity; reuse only for the identical request body */
                "Idempotency-Key": string;
            };
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["RecoveryResetRequest"];
            };
        };
        responses: {
            /** @description Accepted; poll command result */
            202: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RecoveryOperationOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    listReferencePairs: {
        parameters: {
            query?: {
                search?: string;
                after?: string;
                limit?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ReferencePairsResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getDrawdownRearm: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RecoveryOverviewOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    checkDrawdownRearm: {
        parameters: {
            query?: never;
            header: {
                /** @description Stable retry identity; reuse only for the identical request body */
                "Idempotency-Key": string;
            };
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["DrawdownRearmCheckRequest"];
            };
        };
        responses: {
            /** @description Accepted; poll command result */
            202: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RecoveryOperationOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    confirmDrawdownRearm: {
        parameters: {
            query?: never;
            header: {
                /** @description Stable retry identity; reuse only for the identical request body */
                "Idempotency-Key": string;
            };
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["DrawdownRearmRequest"];
            };
        };
        responses: {
            /** @description Accepted; poll command result */
            202: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["RecoveryOperationOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    reviewSpotOutflowLimit: {
        parameters: {
            query?: {
                buy_limit?: "enable" | "disable";
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SpotOutflowReviewOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    confirmSpotOutflowLimit: {
        parameters: {
            query?: never;
            header: {
                /** @description Stable retry identity; reuse only for the identical request body */
                "Idempotency-Key": string;
            };
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["SpotOutflowConfirmation"];
            };
        };
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SpotOutflowReceiptOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    listSessions: {
        parameters: {
            query?: {
                limit?: number;
                cursor?: string | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SessionsPageOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getSessionConfiguration: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                session_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["SessionConfigurationResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getSessionEvents: {
        parameters: {
            query?: {
                limit?: number;
                cursor?: string | null;
                event_type?: string | null;
                source?: ("admin_api" | "scheduler" | "observer" | "cli" | "control" | "order_recovery_supervisor") | null;
                exclude_event_type?: string | null;
            };
            header?: never;
            path: {
                session_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MMEventsPageOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getDailyStatistics: {
        parameters: {
            query?: {
                market?: "spot" | "perpetual" | "all";
                from?: string | null;
                to?: string | null;
                pair?: string | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DailyResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getLiquidity: {
        parameters: {
            query?: {
                market?: "spot" | "perpetual" | "all";
                session_id?: string | null;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["LiquidityResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
    getRuntimeStatus: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Success */
            200: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["StatusResponseOutput"];
                };
            };
            /** @description Invalid JSON */
            400: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Basic authentication required */
            401: {
                headers: {
                    "WWW-Authenticate"?: string;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Origin not permitted */
            403: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Resource not found */
            404: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Control or retry identity conflict */
            409: {
                headers: {
                    /** @description Seconds until a new check may be requested, when present */
                    "Retry-After"?: number;
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "control_version_changed",
                     *       "error": "control_or_idempotency_conflict",
                     *       "fields": [],
                     *       "request_id": "example-request",
                     *       "retry": "refresh_state"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unsupported content type */
            415: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Request validation failed */
            422: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    /**
                     * @example {
                     *       "code": "yaml_configuration_read_only",
                     *       "error": "validation_failed",
                     *       "fields": [
                     *         {
                     *           "code": "yaml_configuration_read_only",
                     *           "path": "references"
                     *         }
                     *       ],
                     *       "request_id": "example-request",
                     *       "retry": "fix_request"
                     *     }
                     */
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Unexpected server error */
            500: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
            /** @description Service/data unavailable */
            503: {
                headers: {
                    /** @description Server-generated diagnostic identifier */
                    "X-Request-ID"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ErrorResponse"];
                };
            };
        };
    };
}
