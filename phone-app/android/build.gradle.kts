allprojects {
    repositories {
        google()
        mavenCentral()
    }
}

val newBuildDir: Directory =
    rootProject.layout.buildDirectory
        .dir("../../build")
        .get()
rootProject.layout.buildDirectory.value(newBuildDir)

subprojects {
    val newSubprojectBuildDir: Directory = newBuildDir.dir(project.name)
    project.layout.buildDirectory.value(newSubprojectBuildDir)

    // This Flutter defaults compileSdk to the android-37 preview, whose target hash
    // isn't resolvable here, so some plugins (e.g. flutter_secure_storage) fail to
    // compile. Force every Android module onto stable API 36 (mirrors LAIT).
    // Registered before the evaluationDependsOn block below forces early evaluation,
    // so afterEvaluate stays valid. Reflection avoids needing AGP types on the root
    // buildscript classpath.
    afterEvaluate {
        val android = extensions.findByName("android")
        if (android != null) {
            runCatching {
                android.javaClass
                    .getMethod("compileSdkVersion", Int::class.javaPrimitiveType)
                    .invoke(android, 36)
            }
        }
    }
}
subprojects {
    project.evaluationDependsOn(":app")

    // Several third-party plugins still compile with source/target 8, which JDK 21+
    // javac flags as obsolete on every build. Silence just that lint.
    tasks.withType<JavaCompile>().configureEach {
        options.compilerArgs.add("-Xlint:-options")
    }
}

tasks.register<Delete>("clean") {
    delete(rootProject.layout.buildDirectory)
}
