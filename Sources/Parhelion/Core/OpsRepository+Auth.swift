import Foundation

struct JudgeAuthActionResult: Sendable {
    let ok: Bool
    let message: String
    let accounts: [JudgeAccountSlot]?
}

private struct JudgeAccountsEnvelope: Decodable {
    let ok: Bool?
    let error: String?
    let accounts: [JudgeAccountSlot]?
}

extension OpsRepository {
    private static func decodeJudgeAccounts(from data: Data) -> [JudgeAccountSlot]? {
        try? JSONDecoder().decode(JudgeAccountsEnvelope.self, from: data).accounts
    }

    func fetchCaptcha() async throws -> (String, String)? {
        let data = try await client.execute(["auth", "judge-captcha", "--json"], timeout: 20.0, allowNonZeroExit: true)
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              (obj["ok"] as? Bool) == true,
              let cid = obj["captcha_id"] as? String,
              let path = obj["svg_path"] as? String else { return nil }
        return (cid, path)
    }

    func loginJudge(
        account: String,
        password: String,
        captchaId: String,
        captchaCode: String,
        accountId: String = "primary",
        label: String = "",
        rememberPassword: Bool = false
    ) async throws -> JudgeAuthActionResult {
        var args = ["auth", "judge-login", "--account", account, "--account-id", accountId, "--json"]
        if !label.isEmpty {
            args += ["--label", label]
        }
        if !captchaId.isEmpty && !captchaCode.isEmpty {
            args += ["--captcha-id", captchaId, "--captcha-code", captchaCode]
        }
        if rememberPassword { args.append("--remember-password") }
        let data = try await client.execute(args, stdinString: password, timeout: 45.0, allowNonZeroExit: true)
        let accounts = Self.decodeJudgeAccounts(from: data)
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            let ok = (obj["ok"] as? Bool) ?? false
            guard ok else {
                return JudgeAuthActionResult(ok: false, message: obj["error"] as? String ?? "Login failed", accounts: accounts)
            }
            if obj["password_saved"] as? Bool == false {
                return JudgeAuthActionResult(ok: true, message: "Signed in. Keychain could not save the password.", accounts: accounts)
            }
            return JudgeAuthActionResult(ok: true, message: "Signed in (\(obj["user_id"] as? String ?? "OK"))", accounts: accounts)
        }
        return JudgeAuthActionResult(ok: false, message: "Invalid response", accounts: accounts)
    }

    func refreshJudgeAccount(id: String?, force: Bool = true) async throws -> JudgeAuthActionResult {
        var args = ["auth", "judge-refresh", "--json"]
        if let id {
            args += ["--account-id", id]
        } else {
            args.append("--all")
        }
        if force { args.append("--force") }
        let data = try await client.execute(args, timeout: id == nil ? 360.0 : 55.0, allowNonZeroExit: true)
        let accounts = Self.decodeJudgeAccounts(from: data)
        guard let obj = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return JudgeAuthActionResult(ok: false, message: "Invalid response", accounts: accounts)
        }
        guard obj["ok"] as? Bool == true else {
            let error = obj["error"] as? String
            return JudgeAuthActionResult(
                ok: false,
                message: error == "no_saved_password" ? "No saved password. Sign in manually." : error ?? "Refresh failed",
                accounts: accounts
            )
        }
        if id != nil {
            return JudgeAuthActionResult(
                ok: true,
                message: obj["skipped"] as? Bool == true ? "Session is still current." : "Session refreshed.",
                accounts: accounts
            )
        }
        let refreshed = (obj["refreshed"] as? [String])?.count ?? 0
        let failed = (obj["failed"] as? [[String: Any]])?.count ?? 0
        if failed > 0 {
            return JudgeAuthActionResult(ok: false, message: "Refreshed \(refreshed) session(s). \(failed) require manual sign-in.", accounts: accounts)
        }
        return JudgeAuthActionResult(ok: true, message: "Refreshed \(refreshed) session(s).", accounts: accounts)
    }

    func forgetJudgePassword(id: String) async throws -> JudgeAuthActionResult {
        let data = try await client.execute(
            ["auth", "judge-forget", "--account-id", id, "--json"], timeout: 15.0, allowNonZeroExit: true
        )
        let accounts = Self.decodeJudgeAccounts(from: data)
        guard let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              obj["ok"] as? Bool == true else {
            return JudgeAuthActionResult(ok: false, message: "Could not forget the Judge password.", accounts: accounts)
        }
        return JudgeAuthActionResult(ok: true, message: "Saved password removed.", accounts: accounts)
    }

    func importJudgeSession(filePath: String, label: String) async throws -> JudgeAuthActionResult {
        var args = ["auth", "judge-import", filePath, "--json"]
        if !label.isEmpty { args += ["--label", label] }
        let data = try await client.execute(args, timeout: 10.0, allowNonZeroExit: true)
        let accounts = Self.decodeJudgeAccounts(from: data)
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            let ok = (obj["ok"] as? Bool) ?? false
            return JudgeAuthActionResult(
                ok: ok,
                message: ok ? "Imported (\(obj["user_id"] as? String ?? "OK"))" : (obj["error"] as? String ?? "Import failed"),
                accounts: accounts
            )
        }
        return JudgeAuthActionResult(ok: false, message: "Invalid response", accounts: accounts)
    }

    func setCaptain(id: String, workspace: String) async throws {
        _ = try await client.execute(["auth", "judge-captain", id, "--workspace", workspace, "--json"])
    }

    func toggleJudgeAccount(id: String, enabled: Bool) async throws -> JudgeAuthActionResult {
        let data = try await client.execute(
            ["auth", "judge-toggle", id, "--enabled", enabled ? "1" : "0", "--json"],
            timeout: 15.0,
            allowNonZeroExit: true
        )
        let env = try? JSONDecoder().decode(JudgeAccountsEnvelope.self, from: data)
        let ok = env?.ok == true
        let msg = ok ? "" : (env?.error ?? "Failed to update account state.")
        return JudgeAuthActionResult(ok: ok, message: msg, accounts: env?.accounts)
    }

    func removeJudgeAccount(id: String) async throws -> JudgeAuthActionResult {
        let data = try await client.execute(["auth", "judge-remove", id, "--json"], timeout: 15.0, allowNonZeroExit: true)
        let env = try? JSONDecoder().decode(JudgeAccountsEnvelope.self, from: data)
        let ok = env?.ok == true
        return JudgeAuthActionResult(ok: ok, message: ok ? "" : (env?.error ?? "Failed to remove account."), accounts: env?.accounts)
    }

    func logoutJudge() async throws -> JudgeAuthActionResult {
        let data = try await client.execute(["auth", "judge-logout", "--json"], timeout: 15.0, allowNonZeroExit: true)
        let env = try? JSONDecoder().decode(JudgeAccountsEnvelope.self, from: data)
        let ok = env?.ok == true
        return JudgeAuthActionResult(ok: ok, message: ok ? "" : (env?.error ?? "Failed to sign out."), accounts: env?.accounts)
    }

    func loginGitCode(token: String) async throws -> (Bool, String) {
        let data = try await client.execute(["auth", "gitcode-login", "--json"], stdinString: token, timeout: 20.0, allowNonZeroExit: true)
        if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any], (obj["ok"] as? Bool) == true {
            return (true, "GitCode token verified & saved")
        }
        return (false, "GitCode authentication failed")
    }
}
