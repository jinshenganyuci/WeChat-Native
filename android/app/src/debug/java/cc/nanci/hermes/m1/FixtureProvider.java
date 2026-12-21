package cc.nanci.hermes.m1;

import android.content.ContentProvider;
import android.content.ContentValues;
import android.database.Cursor;
import android.database.MatrixCursor;
import android.net.Uri;
import android.os.Binder;
import android.os.Bundle;
import android.os.CancellationSignal;
import android.os.ParcelFileDescriptor;
import android.os.Process;
import android.provider.OpenableColumns;

import java.io.File;
import java.io.FileNotFoundException;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;

/** Two synthetic attachments for explicit, read-only shares to the measured OnePlus 13 clone. */
public final class FixtureProvider extends ContentProvider {
    private static final int PROVIDER_UID = 99910048;
    private static final int CLONE_UID = 99910355;
    private static final String PREFIX = "content://cc.nanci.hermes.m1.fixture/v1/";

    private enum Fixture {
        GIF("OrbitM1.gif", "image/gif", R.raw.orbit_m1),
        FILE("M1-check-3240.bin", "application/octet-stream", R.raw.m1_check_3240);

        final String name;
        final String mime;
        final int resource;

        Fixture(String name, String mime, int resource) {
            this.name = name;
            this.mime = mime;
            this.resource = resource;
        }
    }

    @Override
    public boolean onCreate() {
        return Process.myUid() == PROVIDER_UID;
    }

    private static Fixture requireFixture(Uri uri) {
        if (Process.myUid() != PROVIDER_UID || Binder.getCallingUid() != CLONE_UID) {
            throw new SecurityException("Fixture caller denied");
        }
        if (uri != null) {
            for (Fixture fixture : Fixture.values()) {
                if ((PREFIX + fixture.name).equals(uri.toString())) {
                    return fixture;
                }
            }
        }
        throw new IllegalArgumentException("Unknown fixture");
    }

    @Override
    public String getType(Uri uri) {
        return requireFixture(uri).mime;
    }

    @Override
    public Cursor query(Uri uri, String[] projection, String selection,
                        String[] selectionArgs, String sortOrder) {
        Fixture fixture = requireFixture(uri);
        if (selection != null || selectionArgs != null || sortOrder != null) {
            throw new IllegalArgumentException("No fixture query arguments");
        }
        return metadata(fixture, projection);
    }

    @Override
    public Cursor query(Uri uri, String[] projection, Bundle queryArgs, CancellationSignal signal) {
        Fixture fixture = requireFixture(uri);
        if (signal != null) {
            signal.throwIfCanceled();
        }
        if (queryArgs != null && !queryArgs.isEmpty()) {
            throw new IllegalArgumentException("No fixture query arguments");
        }
        return metadata(fixture, projection);
    }

    private Cursor metadata(Fixture fixture, String[] projection) {
        String[] columns = projection == null
                ? new String[] {OpenableColumns.DISPLAY_NAME, OpenableColumns.SIZE}
                : projection;
        if (columns.length == 0 || columns.length > 8
                || (columns.length == 2 && columns[0] != null && columns[0].equals(columns[1]))) {
            throw new IllegalArgumentException("Invalid fixture projection");
        }
        Object[] row = new Object[columns.length];
        for (int i = 0; i < columns.length; i++) {
            if (OpenableColumns.DISPLAY_NAME.equals(columns[i])) {
                row[i] = fixture.name;
            } else if (OpenableColumns.SIZE.equals(columns[i])) {
                try {
                    row[i] = readResource(fixture, null);
                } catch (IOException unavailable) {
                    throw new IllegalStateException("Fixture size unavailable");
                }
            } else if ("mime_type".equals(columns[i])) {
                row[i] = fixture.mime;
            } else {
                // A content URI has no shareable _data path. Legacy consumers may ask anyway.
                row[i] = null;
            }
        }
        MatrixCursor result = new MatrixCursor(columns, 1);
        result.addRow(row);
        return result;
    }

    @Override
    public ParcelFileDescriptor openFile(Uri uri, String mode) throws FileNotFoundException {
        Fixture fixture = requireFixture(uri);
        if (!"r".equals(mode)) {
            throw new FileNotFoundException("Read-only fixtures");
        }
        // A raw-resource descriptor can expose other APK bytes to a caller that seeks.
        // Isolate one resource in a private file, then unlink it before returning the read FD.
        try {
            File temp = File.createTempFile("m1-fixture-", ".tmp", getContext().getCacheDir());
            try {
                try (FileOutputStream out = new FileOutputStream(temp)) {
                    readResource(fixture, out);
                }
                ParcelFileDescriptor fd = ParcelFileDescriptor.open(temp,
                        ParcelFileDescriptor.MODE_READ_ONLY);
                if (!temp.delete()) {
                    fd.close();
                    throw new IOException("Could not unlink fixture");
                }
                android.util.Log.i("HermesFixture", "opened_readonly_" + fixture.name);
                return fd;
            } finally {
                if (temp.exists()) {
                    temp.delete();
                }
            }
        } catch (IOException unavailable) {
            throw new FileNotFoundException("Fixture unavailable");
        }
    }

    private long readResource(Fixture fixture, FileOutputStream output) throws IOException {
        try (InputStream in = getContext().getResources().openRawResource(fixture.resource)) {
            long size = 0;
            byte[] buffer = new byte[8192];
            int count;
            while ((count = in.read(buffer)) != -1) {
                if (output != null) {
                    output.write(buffer, 0, count);
                }
                size += count;
            }
            return size;
        }
    }

    @Override
    public Uri insert(Uri uri, ContentValues values) {
        throw new SecurityException("Read-only fixtures");
    }

    @Override
    public int update(Uri uri, ContentValues values, String selection, String[] selectionArgs) {
        throw new SecurityException("Read-only fixtures");
    }

    @Override
    public int delete(Uri uri, String selection, String[] selectionArgs) {
        throw new SecurityException("Read-only fixtures");
    }
}
