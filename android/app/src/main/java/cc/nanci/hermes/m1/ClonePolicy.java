package cc.nanci.hermes.m1;

/** Pure, deliberately narrow M1 admission checks. No fallback to other users/builds. */
public final class ClonePolicy {
    public static final String PACKAGE = "com.tencent.mm";
    public static final String BUILD = "8.0.81";
    public static final long CODE = 3240;
    public static final String CERT = "0fe4ff85c215918396dadc7cd8ce6963339af33d37751a56e54c7206b63a3c7c";
    public static final String APK = "9c95d2d2ce0c2d448dd199e061c5f17601a7325d9746e60cfcdc581057dbd1ef";
    private ClonePolicy() {}

    public static boolean acceptsHost(int uid, String pkg, String process, int appUid) {
        // Pinned to the measured OnePlus 13 clone UID, not just a package or model string.
        return uid == 99910355 && appUid == uid && PACKAGE.equals(pkg) && PACKAGE.equals(process);
    }

    public static boolean acceptsBuild(String version, long code, String cert, boolean is64Bit) {
        return is64Bit && CODE == code && BUILD.equals(version) && CERT.equals(cert);
    }
}
