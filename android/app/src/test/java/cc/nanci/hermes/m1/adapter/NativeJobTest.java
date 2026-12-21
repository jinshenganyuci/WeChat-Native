package cc.nanci.hermes.m1.adapter;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertThrows;
import static org.junit.Assert.assertTrue;
import java.io.IOException;
import org.junit.Test;

public final class NativeJobTest {
    @Test public void legacyBindingDisablesOnlyTheNewKinds() {
        for (String kind : new String[]{"text", "image", "native_gif", "file"}) {
            assertTrue(NativeJob.supported(kind, false));
            assertTrue(NativeJob.supported(kind, true));
        }
        for (String kind : new String[]{"video", "quote"}) {
            assertFalse(NativeJob.supported(kind, false));
            assertTrue(NativeJob.supported(kind, true));
        }
        for (String kind : new String[]{"", null, "voice", "audio", "QUOTE", "unknown"}) {
            assertFalse(NativeJob.supported(kind, false));
            assertFalse(NativeJob.supported(kind, true));
        }
    }

    @Test public void mediaLimitsAndReceiptProbesMatchTheBridge() {
        for (String kind : new String[]{"image", "file", "native_gif", "video"}) {
            assertEquals(2_147_483_647L, NativeJob.mediaLimit(kind));
        }
        for (String kind : new String[]{"text", "quote", "voice", "unknown"}) {
            assertEquals(0, NativeJob.mediaLimit(kind));
            assertFalse(NativeJob.needsFile(kind, false));
            assertFalse(NativeJob.needsFile(kind, true));
        }
        for (String kind : new String[]{"image", "file", "native_gif"}) {
            assertTrue(NativeJob.needsFile(kind, false));
            assertTrue(NativeJob.needsFile(kind, true));
        }
        assertTrue(NativeJob.needsFile("video", false));
        assertFalse(NativeJob.needsFile("video", true));
    }

    @Test public void compatibilityFallbackChangesTheSelectedRouteOnce() throws Exception {
        for (String kind : new String[]{"image", "native_gif", "video"}) {
            NativeJob.MediaRoute route = new NativeJob.MediaRoute(kind);
            assertTrue(route.matches(kind, false));
            assertFalse(route.matches("file", false));
            assertTrue(route.useFile());
            assertEquals("file", route.selected());
            assertFalse(route.useFile());
            assertFalse(route.matches(kind, false));
            assertTrue(route.matches("file", false));
            route.beginSubmission();
            assertThrows(IOException.class, route::beginSubmission);
        }
    }

    @Test public void aNativeInvocationClosesTheFallbackPathBeforeItsOutcome() throws Exception {
        for (String kind : new String[]{"image", "native_gif", "video", "file", "quote", "text"}) {
            NativeJob.MediaRoute route = new NativeJob.MediaRoute(kind);
            route.beginSubmission();
            assertTrue(route.submissionStarted());
            assertFalse(route.closeBeforeSubmission());
            assertFalse(route.useFile());
            assertEquals(kind, route.selected());
        }
    }

    @Test public void aFileThenTextAndFurtherRecipientsEachGetOneIndependentSubmission() throws Exception {
        String[] kinds = {"file", "text", "text", "mention", "file"};
        String[] targets = {"123@chatroom", "123@chatroom", "wxid_friend", "456@chatroom", "wxid_second"};
        for (int i = 0; i < kinds.length; i++) {
            String target = targets[i];
            long localId = i + 1;
            assertTrue(NativeTarget.valid(target));
            assertTrue(NativeJob.supported(kinds[i], true, true));
            NativeJob.MediaRoute route = new NativeJob.MediaRoute(kinds[i]);
            route.beginSubmission();
            assertThrows(IOException.class, route::beginSubmission);
            assertTrue(NativeTarget.outgoing(target, localId, target, localId, 1));
            assertFalse(NativeTarget.outgoing(target, localId, target, localId - 1, 1));
        }
    }

    @Test public void reportingPreSubmitFailureFencesEveryLaterInvocation() {
        for (String kind : new String[]{"image", "native_gif", "video", "file", "quote", "text"}) {
            NativeJob.MediaRoute route = new NativeJob.MediaRoute(kind);
            assertTrue(route.closeBeforeSubmission());
            assertTrue(route.closeBeforeSubmission());
            assertFalse(route.submissionStarted());
            assertFalse(route.useFile());
            assertThrows(IOException.class, route::beginSubmission);
        }
    }

    @Test public void readOnlyMediaProbesCanRecognizeAnEarlierDocumentFallback() {
        for (String kind : new String[]{"image", "native_gif", "video"}) {
            NativeJob.MediaRoute route = new NativeJob.MediaRoute(kind);
            assertTrue(route.matches(kind, true));
            assertTrue(route.matches("file", true));
            assertFalse(route.matches("text", true));
            assertFalse(route.matches("file", false));
        }
        for (String kind : new String[]{"quote", "text"}) {
            NativeJob.MediaRoute route = new NativeJob.MediaRoute(kind);
            assertFalse(route.useFile());
            assertFalse(route.matches("file", true));
        }
    }

    @Test public void quoteIdsAreExactPositiveDecimalStringsForControlledTargetsOnly() throws Exception {
        assertEquals(1L, NativeJob.quoteId("quote", "wxid_a", "1"));
        assertEquals(Long.MAX_VALUE, NativeJob.quoteId("quote", "999@chatroom", "9223372036854775807"));
        for (Object bad : new Object[]{null, 42L, 1.0, true, "0", "01", "-1", "+1", " 1", "1\n",
                "1e4", "1.0", "１", "9223372036854775808", "10000000000000000000"}) {
            assertThrows(IOException.class, () -> NativeJob.quoteId("quote", "wxid_a", bad));
        }
        for (String target : new String[]{null, "filehelper", "gh_robot", "all", "bad@room"}) {
            assertThrows(IOException.class, () -> NativeJob.quoteId("quote", target, "9"));
        }
        for (String kind : new String[]{"text", "video", "voice", "file"}) {
            assertEquals(0L, NativeJob.quoteId(kind, "wxid_a", null));
            assertThrows(IOException.class, () -> NativeJob.quoteId(kind, "wxid_a", "9"));
        }
    }
}
