// .teamcity/settings.kts: the build configuration Weirkey queues builds of (Kotlin DSL, with
// versioned settings on the configured branch). Agents need Terraform and Python 3.12 or newer.
import jetbrains.buildServer.configs.kotlin.*
import jetbrains.buildServer.configs.kotlin.buildSteps.script

version = "2024.03"

project {
    buildType(Weirkey)
}

object Weirkey : BuildType({
    // TeamCity prefixes the project ID: in a project with ID Infra, this is Infra_Weirkey.
    id("Weirkey")
    name = "weirkey"

    vcs {
        root(DslContext.settingsRoot)
    }

    params {
        // Read by `weirkey terraform run` as evidence of what ran.
        param("env.BRANCH_NAME", "%teamcity.build.branch%")
        param("env.GIT_COMMIT", "%build.vcs.number%")
        // Store the runner token in TeamCity (Project settings > Tokens) and paste its reference.
        password("env.WEIRKEY_RUNNER_TOKEN", "credentialsJSON:REPLACE_WITH_TOKEN_REFERENCE")
        // Set only by Weirkey, for each build it queues; a password, so TeamCity hides it.
        password("env.WEIRKEY_RUN_KEY", "", display = ParameterDisplay.HIDDEN)
    }

    steps {
        script {
            name = "weirkey"
            scriptContent = "sh .teamcity/weirkey.sh"
        }
    }

    // Weirkey cancels a build only before its apply starts, so don't stop a slow apply. 0 would
    // fall back to the server's default build timeout; set a limit longer than any apply.
    failureConditions {
        executionTimeoutMin = 1440
    }
})
