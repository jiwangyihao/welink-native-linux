/* Ordinary 7.59.1 searchAdapter contract. See fixtures/search_contract.json.
 * This is an account-scoped cache, not a second contact data source. A build
 * replaces the returned record but appends search terms, as the reference does.
 * The four indexes paginate independently; the final rows retain insertion order.
 */
#define _GNU_SOURCE
#include "search_fts.h"
#include "../native_storage.h"
#include "../kmc_compat.h"
#include <glib.h>
#include <json-c/json.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static GMutex lock;
static sqlite3 *database;
static GHashTable *pronunciations;
static char *active_directory, *active_dictionary;
static _Thread_local char failure[192];
static _Thread_local char *response;

static int fail(int code, const char *message)
{
    g_strlcpy(failure, message, sizeof(failure));
    return code;
}

const char *search_fts_error(void) { return failure; }

static void close_index(void)
{
    if (database) sqlite3_close(database);
    database = NULL;
    if (pronunciations) g_hash_table_unref(pronunciations);
    pronunciations = NULL;
    g_clear_pointer(&active_directory, g_free);
    g_clear_pointer(&active_dictionary, g_free);
}

void search_fts_shutdown(void)
{
    g_mutex_lock(&lock);
    close_index();
    g_clear_pointer(&response, g_free);
    failure[0] = 0;
    g_mutex_unlock(&lock);
}

static struct json_object *parse(const char *text, enum json_type type)
{
    if (!text) return NULL;
    size_t length = strlen(text);
    if (length >= INT_MAX) return NULL;
    struct json_tokener *tokener = json_tokener_new();
    if (!tokener) return NULL;
    json_tokener_set_flags(tokener, JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
    struct json_object *value = json_tokener_parse_ex(tokener, text, (int)length + 1);
    if (json_tokener_get_error(tokener) != json_tokener_success ||
        !json_object_is_type(value, type)) {
        if (value) json_object_put(value);
        value = NULL;
    }
    json_tokener_free(tokener);
    return value;
}

static const char *string_field(struct json_object *object, const char *name)
{
    struct json_object *value = NULL;
    if (!json_object_is_type(object, json_type_object)) return NULL;
    if (!json_object_object_get_ex(object, name, &value) ||
        !json_object_is_type(value, json_type_string)) return NULL;
    const char *text = json_object_get_string(value);
    if (strlen(text) != (size_t)json_object_get_string_len(value)) return NULL;
    return text;
}

/* Do not follow a profile/index symlink, chmod an existing directory, or repair
 * another owner's files. All descendants of native-v1 are private to this cache. */
static int open_root(const char *path)
{
    if (!path || path[0] != '/') { errno = EINVAL; return -1; }
    int fd = open("/", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (fd < 0) return -1;
    char *copy = g_strdup(path), *save = NULL;
    for (char *part = strtok_r(copy, "/", &save); part; part = strtok_r(NULL, "/", &save)) {
        if (!strcmp(part, ".") || !strcmp(part, "..")) { errno = EINVAL; goto failed; }
        int next = openat(fd, part, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
        if (next < 0) goto failed;
        close(fd); fd = next;
    }
    struct stat st;
    if (fstat(fd, &st) || st.st_uid != geteuid() || (st.st_mode & 0022)) {
        errno = EACCES; goto failed;
    }
    g_free(copy);
    return fd;
failed:;
    int error = errno;
    close(fd); g_free(copy); errno = error;
    return -1;
}

static int child_directory(int parent, const char *name, int private)
{
    if (mkdirat(parent, name, 0700) && errno != EEXIST) return -1;
    int fd = openat(parent, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC);
    if (fd < 0) return -1;
    struct stat st;
    if (fstat(fd, &st) || st.st_uid != geteuid() || (st.st_mode & (private ? 0077 : 0022))) {
        close(fd); errno = EACCES; return -1;
    }
    return fd;
}

static int owned_file(int directory, const char *name)
{
    struct stat st;
    if (fstatat(directory, name, &st, AT_SYMLINK_NOFOLLOW)) return errno == ENOENT ? 0 : errno;
    return S_ISREG(st.st_mode) && st.st_uid == geteuid() && st.st_nlink == 1 && !(st.st_mode & 0077)
        ? 0 : EACCES;
}

static int prepare_directory(const char *root, const char *scope)
{
    int fd = open_root(root);
    if (fd < 0) return errno;
    const char *parts[] = {"globalSearch", "native-v1", scope};
    for (size_t i = 0; i < G_N_ELEMENTS(parts); ++i) {
        int next = child_directory(fd, parts[i], i != 0);
        int error = errno;
        close(fd);
        if (next < 0) return error;
        fd = next;
    }
    const char *files[] = {"contacts.db", "contacts.db-wal", "contacts.db-shm",
                          "contacts.db-journal", "config.db"};
    int error = 0;
    for (size_t i = 0; !error && i < G_N_ELEMENTS(files); ++i) error = owned_file(fd, files[i]);
    int keys = error ? -1 : child_directory(fd, "kmc", 1);
    if (!error && keys < 0) error = errno;
    if (!error) error = owned_file(keys, "kmcStore.dat");
    if (!error) error = owned_file(keys, "kmcStore_bak.dat");
    if (keys >= 0) close(keys);
    close(fd);
    return error;
}

static char *without_tones(const char *value)
{
    char *decomposed = g_utf8_normalize(value, -1, G_NORMALIZE_NFD);
    if (!decomposed) return NULL;
    GString *result = g_string_sized_new(strlen(decomposed));
    for (const char *p = decomposed; *p; p = g_utf8_next_char(p)) {
        gunichar ch = g_utf8_get_char(p);
        /* The ordinary dictionary uses v for ü, including its tone variants. */
        if (ch == 'u' && g_utf8_get_char(g_utf8_next_char(p)) == 0x308) ch = 'v';
        if (g_unichar_type(ch) != G_UNICODE_NON_SPACING_MARK) g_string_append_unichar(result, ch);
    }
    g_free(decomposed);
    return g_string_free(result, FALSE);
}

static int load_dictionary(const char *filename, char **checksum)
{
    char *text = NULL;
    gsize length = 0;
    if (!g_file_get_contents(filename, &text, &length, NULL))
        return fail(SQLITE_CANTOPEN, "Search pronunciation dictionary cannot be read");
    if (memchr(text, 0, length) || !g_utf8_validate(text, length, NULL)) {
        g_free(text);
        return fail(SQLITE_CORRUPT, "Search pronunciation dictionary is invalid");
    }
    *checksum = g_compute_checksum_for_data(G_CHECKSUM_SHA256, (const guchar *)text, length);
    pronunciations = g_hash_table_new_full(g_direct_hash, g_direct_equal, NULL, g_free);
    char *save = NULL;
    int result = SQLITE_OK;
    for (char *line = strtok_r(text, "\n", &save); line; line = strtok_r(NULL, "\n", &save)) {
        if (*line == '#' || !*line || *line == '\r') continue;
        char *end;
        if (strncmp(line, "U+", 2)) { result = SQLITE_CORRUPT; break; }
        unsigned long point = strtoul(line + 2, &end, 16);
        if (*end != ':' || point > 0x10ffff || !g_unichar_validate((gunichar)point)) {
            result = SQLITE_CORRUPT; break;
        }
        char *first = end + 1;
        while (*first == ' ') ++first;
        end = first + strcspn(first, ", #\r");
        *end = 0;
        char *plain = without_tones(first);
        if (!plain || !*plain) { g_free(plain); result = SQLITE_CORRUPT; break; }
        g_hash_table_insert(pronunciations, GUINT_TO_POINTER((guint)point), plain);
    }
    g_free(text);
    if (!g_hash_table_size(pronunciations)) result = SQLITE_CORRUPT;
    if (result) fail(result, "Search pronunciation dictionary is invalid");
    return result;
}

/* These are the observed ordinary routing classes, not locale-dependent
 * isalpha(). Mixed names use romanized terms rather than raw character terms. */
static int latin_name(const char *text, size_t length, int digits_first)
{
    if (!length || !(g_ascii_isalpha(*text) || (digits_first && g_ascii_isdigit(*text)))) return 0;
    for (size_t i = 0; i < length; ++i)
        if (!g_ascii_isalnum(text[i]) && text[i] != ' ' && text[i] != '-' && text[i] != '_' && text[i] != '.') return 0;
    return 1;
}

static int wide_name(const char *text, size_t length)
{
    int letters = 0;
    for (const char *p = text; p < text + length; p = g_utf8_next_char(p)) {
        gunichar ch = g_utf8_get_char(p);
        if (ch == ' ' || ch == 0xb7) continue;
        if (ch < 0x80 || ch > 0xffff || !g_unichar_isalpha(ch)) return 0;
        letters = 1;
    }
    return letters;
}

struct tokenizer {
    fts5_tokenizer unicode;
    Fts5Tokenizer *instance;
    int account;
};

static int tokenizer_create(void *context, const char **args, int count, Fts5Tokenizer **out)
{
    if (count != 1 || (strcmp(args[0], "account") && strcmp(args[0], "remark"))) return SQLITE_MISUSE;
    fts5_api *api = context;
    struct tokenizer *self = g_new0(struct tokenizer, 1);
    self->account = !strcmp(args[0], "account");
    void *unicode_context = NULL;
    int result = api->xFindTokenizer(api, "unicode61", &unicode_context, &self->unicode);
    if (!result) result = self->unicode.xCreate(unicode_context, NULL, 0, &self->instance);
    if (result) { g_free(self); return result; }
    *out = (Fts5Tokenizer *)self;
    return SQLITE_OK;
}

static void tokenizer_delete(Fts5Tokenizer *tokenizer)
{
    struct tokenizer *self = (struct tokenizer *)tokenizer;
    self->unicode.xDelete(self->instance);
    g_free(self);
}

typedef int (*token_callback)(void *, int, const char *, int, int, int);
struct token_output { void *context; token_callback emit; };

/* Generated tokens are not source highlights. Offsets must nevertheless remain
 * inside the stored field; the app consumes complete records, not snippets. */
static int generated_token(void *context, int flags, const char *token, int size, int start, int end)
{
    (void)start; (void)end;
    struct token_output *output = context;
    return output->emit(output->context, flags, token, size, 0, 0);
}

static int tokenize_piece(struct tokenizer *self, struct token_output *output,
                          const char *text, int length)
{
    return self->unicode.xTokenize(self->instance, output, FTS5_TOKENIZE_DOCUMENT,
                                  text, length, generated_token);
}

/* Token order is observable through FTS phrases, not just BM25. The ordinary
 * Win32 library uses a string set with FNV-1a32, eight initial buckets, insertion
 * at a bucket's head and post-insertion rehash. Native adjacency captures cover
 * both growth boundaries and distinguish this from sorted/insertion ordering. */
struct term {
    struct term *previous, *next;
    uint32_t hash;
    size_t length;
    char text[];
};

struct term_set {
    struct term *first, *last, **buckets, *initial[8];
    size_t count, bucket_count;
};

static void link_term(struct term_set *set, struct term *term)
{
    size_t bucket = term->hash & (set->bucket_count - 1);
    struct term *next = set->buckets[bucket];
    term->next = next;
    term->previous = next ? next->previous : set->last;
    if (term->previous) term->previous->next = term;
    else set->first = term;
    if (next) next->previous = term;
    else set->last = term;
    set->buckets[bucket] = term;
}

static int add_term(struct term_set *set, const char *text, size_t length)
{
    uint32_t hash = UINT32_C(2166136261);
    for (size_t i = 0; i < length; ++i) hash = (hash ^ (unsigned char)text[i]) * UINT32_C(16777619);
    size_t bucket = hash & (set->bucket_count - 1);
    for (struct term *term = set->buckets[bucket];
         term && (term->hash & (set->bucket_count - 1)) == bucket; term = term->next)
        if (term->hash == hash && term->length == length && !memcmp(term->text, text, length)) return SQLITE_OK;
    if (length > INT_MAX || length > SIZE_MAX - sizeof(struct term) - 1) return SQLITE_TOOBIG;
    struct term *term = g_try_malloc(sizeof(*term) + length + 1);
    if (!term) return SQLITE_NOMEM;
    term->hash = hash; term->length = length;
    memcpy(term->text, text, length); term->text[length] = 0;
    link_term(set, term);
    if (++set->count > set->bucket_count) {
        size_t factor = set->bucket_count < 512 ? 8 : 2;
        if (set->bucket_count > SIZE_MAX / factor / sizeof(*set->buckets)) return SQLITE_TOOBIG;
        size_t count = set->bucket_count * factor;
        struct term **buckets = g_try_new0(struct term *, count);
        if (!buckets) return SQLITE_NOMEM;
        if (set->buckets != set->initial) g_free(set->buckets);
        set->buckets = buckets; set->bucket_count = count;
        term = set->first; set->first = set->last = NULL;
        while (term) {
            struct term *next = term->next;
            link_term(set, term);
            term = next;
        }
    }
    return SQLITE_OK;
}

static int pinyin_terms(const char *text, size_t length, GString *output)
{
    struct word { const char *text; size_t length; };
    GArray *words = g_array_new(FALSE, FALSE, sizeof(struct word));
    const char *end = text + length;
    for (const char *p = text; p < end;) {
        if (*p == ' ') { ++p; continue; }
        gunichar ch = g_utf8_get_char(p);
        const char *next = g_utf8_next_char(p);
        const char *syllable = ch <= 0xffff ? g_hash_table_lookup(pronunciations, GUINT_TO_POINTER(ch)) : NULL;
        struct word word;
        if (syllable) {
            word = (struct word){syllable, strlen(syllable)};
        } else {
            while (next < end && *next != ' ') {
                gunichar following = g_utf8_get_char(next);
                if (following <= 0xffff && g_hash_table_contains(pronunciations, GUINT_TO_POINTER(following))) break;
                next = g_utf8_next_char(next);
            }
            word = (struct word){p, (size_t)(next - p)};
        }
        g_array_append_val(words, word);
        p = next;
    }
    struct term_set set = {.bucket_count = 8};
    set.buckets = set.initial;
    GString *combined = g_string_sized_new(length);
    int result = SQLITE_OK;
    for (guint i = 0; !result && i < words->len; ++i) {
        g_string_truncate(combined, 0);
        for (guint j = i; !result && j < words->len; ++j) {
            const struct word *word = &g_array_index(words, struct word, j);
            g_string_append_len(combined, word->text, word->length);
            result = add_term(&set, combined->str, combined->len);
        }
    }
    if (!result && words->len > 1) {
        g_string_truncate(combined, 0);
        /* The original takes the first UTF-8 byte of an unmapped word. An
         * accented Latin initial must not invent an ASCII initial match. */
        for (guint i = 0; i < words->len; ++i)
            g_string_append_c(combined, g_array_index(words, struct word, i).text[0]);
        result = add_term(&set, combined->str, combined->len);
    }
    g_string_truncate(output, 0);
    for (struct term *term = set.first; term;) {
        struct term *next = term->next;
        if (!result) {
            if (output->len) g_string_append_c(output, ' ');
            g_string_append_len(output, term->text, term->length);
            if (output->len > INT_MAX) result = SQLITE_TOOBIG;
        }
        g_free(term); term = next;
    }
    if (set.buckets != set.initial) g_free(set.buckets);
    g_string_free(combined, TRUE);
    g_array_unref(words);
    return result;
}

static int tokenizer_run(Fts5Tokenizer *tokenizer, void *context, int flags,
                          const char *text, int length, token_callback emit)
{
    struct tokenizer *self = (struct tokenizer *)tokenizer;
    const char *separator = self->account ? memchr(text, 0, length) : NULL;
    /* The account column itself is indexed with unicode61, but only tokens is
     * searched. Its size contributes to BM25. NUL marks the tokens column's
     * pair of welinkId/workId inputs; public strings cannot contain NUL. */
    if (!(flags & FTS5_TOKENIZE_DOCUMENT) || (self->account && !separator))
        return self->unicode.xTokenize(self->instance, context, flags, text, length, emit);
    struct token_output output = {context, emit};
    const char *end = text + length;
    if (self->account) {
        const char *work = separator + 1;
        size_t common = 0;
        while (common < (size_t)(separator - text) && common < (size_t)(end - work) &&
               separator[-1 - (ptrdiff_t)common] == end[-1 - (ptrdiff_t)common]) ++common;
        for (const char *p = text; separator - p >= 4; p = g_utf8_next_char(p)) {
            int result = tokenize_piece(self, &output, p, (int)(separator - p));
            if (result) return result;
        }
        /* Every suffix within one input has a different length. Deduplicating
         * the two sources therefore needs only their common suffix length,
         * not a quadratic allocation or another hash table. */
        for (const char *p = work; end - p >= 4 && (size_t)(end - p) > common; p = g_utf8_next_char(p)) {
            int result = tokenize_piece(self, &output, p, (int)(end - p));
            if (result) return result;
        }
    } else {
        /* Remark suffixes include short strings and retain their source order.
         * Emitting directly preserves cross-suffix phrase matches without
         * materializing a quadratic concatenation. */
        for (const char *p = text; p < end; p = g_utf8_next_char(p)) {
            int result = tokenize_piece(self, &output, p, (int)(end - p));
            if (result) return result;
        }
    }
    return SQLITE_OK;
}

static int install_tokenizer(sqlite3 *db)
{
    fts5_api *api = NULL;
    sqlite3_stmt *statement = NULL;
    int result = sqlite3_prepare_v2(db, "SELECT fts5(?1)", -1, &statement, NULL);
    if (!result) result = sqlite3_bind_pointer(statement, 1, &api, "fts5_api_ptr", NULL);
    if (!result) {
        int step = sqlite3_step(statement);
        result = step == SQLITE_ROW && api ? SQLITE_OK : SQLITE_ERROR;
    }
    sqlite3_finalize(statement);
    fts5_tokenizer methods = {tokenizer_create, tokenizer_delete, tokenizer_run};
    if (!result) result = api->xCreateTokenizer(api, "welink_search", api, &methods, NULL);
    return result;
}

static int schema(const char *dictionary_checksum)
{
    const char *sql =
        "BEGIN IMMEDIATE;"
        "CREATE TABLE IF NOT EXISTS search_meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS contacts(sequence INTEGER PRIMARY KEY AUTOINCREMENT,"
        " account TEXT NOT NULL UNIQUE,record TEXT NOT NULL);"
        "CREATE VIRTUAL TABLE IF NOT EXISTS names USING fts5(account UNINDEXED,tokens,tokenize='unicode61');"
        "CREATE VIRTUAL TABLE IF NOT EXISTS pinyin USING fts5(account UNINDEXED,tokens,tokenize='unicode61');"
        "CREATE VIRTUAL TABLE IF NOT EXISTS accounts USING fts5(account,tokens,tokenize='welink_search account');"
        "CREATE VIRTUAL TABLE IF NOT EXISTS remarks USING fts5(account UNINDEXED,tokens,tokenize='welink_search remark');";
    int result = sqlite3_exec(database, sql, NULL, NULL, NULL);
    sqlite3_stmt *statement = NULL;
    if (!result) result = sqlite3_prepare_v2(database,
        "INSERT OR IGNORE INTO search_meta VALUES('dictionary',?1),('schema','1')", -1, &statement, NULL);
    if (!result) result = sqlite3_bind_text(statement, 1, dictionary_checksum, -1, SQLITE_STATIC);
    if (!result) { int step = sqlite3_step(statement); result = step == SQLITE_DONE ? SQLITE_OK : step; }
    sqlite3_finalize(statement); statement = NULL;
    if (!result) result = sqlite3_prepare_v2(database,
        "SELECT (SELECT value FROM search_meta WHERE key='dictionary')=?1 AND "
        "(SELECT value FROM search_meta WHERE key='schema')='1'", -1, &statement, NULL);
    if (!result) result = sqlite3_bind_text(statement, 1, dictionary_checksum, -1, SQLITE_STATIC);
    if (!result && (sqlite3_step(statement) != SQLITE_ROW || !sqlite3_column_int(statement, 0))) result = SQLITE_MISMATCH;
    sqlite3_finalize(statement);
    if (!result) result = sqlite3_exec(database, "COMMIT", NULL, NULL, NULL);
    if (result) sqlite3_exec(database, "ROLLBACK", NULL, NULL, NULL);
    if (!result) result = sqlite3_exec(database, "CREATE TEMP TABLE matched(account TEXT PRIMARY KEY)", NULL, NULL, NULL);
    return result;
}

int init_fts(const char *configuration_json)
{
    g_mutex_lock(&lock);
    failure[0] = 0;
    struct json_object *configuration = parse(configuration_json, json_type_object);
    const char *user = configuration ? string_field(configuration, "userId") : NULL;
    const char *tenant = configuration ? string_field(configuration, "tenantId") : NULL;
    const char *version = configuration ? string_field(configuration, "versionType") : NULL;
    const char *root = configuration ? string_field(configuration, "appPath") : NULL;
    const char *logs = configuration ? string_field(configuration, "logPath") : NULL;
    const char *dll = configuration ? string_field(configuration, "dllPath") : NULL;
    int result = SQLITE_OK;
    if (!user || !*user || !tenant || !*tenant || !version || !*version ||
        !root || *root != '/' || !logs || *logs != '/' || !dll || *dll != '/') {
        close_index();
        result = fail(SQLITE_MISUSE, "Search initialization requires an account, tenant and absolute paths");
        goto done;
    }
    GChecksum *checksum = g_checksum_new(G_CHECKSUM_SHA256);
    const char *identity[] = {user, tenant, version};
    for (size_t i = 0; i < G_N_ELEMENTS(identity); ++i) {
        char length[32];
        int count = snprintf(length, sizeof(length), "%zu:", strlen(identity[i]));
        g_checksum_update(checksum, (const guchar *)length, count);
        g_checksum_update(checksum, (const guchar *)identity[i], strlen(identity[i]));
    }
    const char *scope = g_checksum_get_string(checksum);
    char *directory = g_build_filename(root, "globalSearch", "native-v1", scope, NULL);
    char *dictionary = g_build_filename(dll, "data", "pinyin.txt", NULL);
    if (database && !strcmp(active_directory, directory) && !strcmp(active_dictionary, dictionary)) {
        g_free(directory); g_free(dictionary); g_checksum_free(checksum);
        goto done;
    }
    /* Failed reinitialization must never leave a previous account queryable. */
    close_index();
    if (prepare_directory(root, scope)) result = fail(SQLITE_CANTOPEN, "Search cache directory is not privately owned or cannot be opened");
    char *dictionary_checksum = NULL;
    if (!result) result = load_dictionary(dictionary, &dictionary_checksum);
    char *metadata = g_build_filename(directory, "config.db", NULL);
    char *data = g_build_filename(directory, "contacts.db", NULL);
    char *keys = g_build_filename(directory, "kmc", NULL);
    char *primary = g_build_filename(keys, "kmcStore.dat", NULL);
    char *backup = g_build_filename(keys, "kmcStore_bak.dat", NULL);
    struct native_storage_key key = {0};
    struct stat st;
    int exists = lstat(data, &st) == 0;
    if (!result && !exists && errno != ENOENT) result = fail(SQLITE_CANTOPEN, "Search cache file cannot be inspected");
    if (!result && exists && access(primary, F_OK) && access(backup, F_OK))
        result = fail(SQLITE_AUTH, "Existing search cache has no encryption store");
    if (!result && kmc_initialize_paths(primary, backup)) result = fail(SQLITE_AUTH, "Search encryption store cannot be initialized");
    if (!result && native_storage_load_key(metadata, keys, scope, !exists, &key))
        result = fail(SQLITE_AUTH, "Search encryption metadata cannot be authenticated");
    if (!result) {
        result = native_storage_open(data, key.password, 1, &database);
        if (result) fail(result, "Search database cannot be opened or authenticated");
    }
    native_storage_clear_key(&key);
    if (!result) {
        sqlite3_busy_timeout(database, 5000);
        result = install_tokenizer(database);
        if (result) fail(result, "Required search tokenizer is unavailable");
    }
    if (!result) {
        result = sqlite3_exec(database, "PRAGMA temp_store=MEMORY; PRAGMA journal_mode=WAL", NULL, NULL, NULL);
        if (!result) result = schema(dictionary_checksum);
        if (result) fail(result, "Search schema or pronunciation dictionary is incompatible");
    }
    if (!result) { active_directory = directory; active_dictionary = dictionary; }
    else { close_index(); g_free(directory); g_free(dictionary); }
    g_free(dictionary_checksum); g_free(metadata); g_free(data); g_free(keys);
    g_free(primary); g_free(backup); g_checksum_free(checksum);
done:
    if (configuration) json_object_put(configuration);
    g_mutex_unlock(&lock);
    return result;
}

static int insert(sqlite3_stmt *statement, const char *account, const char *text, int length)
{
    sqlite3_reset(statement);
    sqlite3_clear_bindings(statement);
    int result = sqlite3_bind_text(statement, 1, account, -1, SQLITE_STATIC);
    if (!result) result = sqlite3_bind_text(statement, 2, text, length, SQLITE_STATIC);
    if (!result) { int step = sqlite3_step(statement); result = step == SQLITE_DONE ? SQLITE_OK : step; }
    /* Release SQLITE_STATIC references before their source object/buffer dies. */
    sqlite3_reset(statement);
    sqlite3_clear_bindings(statement);
    return result;
}

int build_fts_index(const char *contact_array_json)
{
    g_mutex_lock(&lock);
    failure[0] = 0;
    int result = SQLITE_OK;
    struct json_object *rows = NULL;
    sqlite3_stmt *statements[5] = {0};
    if (!database) { result = fail(SQLITE_MISUSE, "Search is not initialized"); goto done; }
    rows = parse(contact_array_json, json_type_array);
    if (!rows) { result = fail(SQLITE_MISUSE, "Search build requires a JSON contact array"); goto done; }
    const char *sql[] = {
        "INSERT OR REPLACE INTO contacts(account,record) VALUES(?1,?2)",
        "INSERT INTO names(account,tokens) VALUES(?1,?2)",
        "INSERT INTO pinyin(account,tokens) VALUES(?1,?2)",
        "INSERT INTO accounts(account,tokens) VALUES(?1,?2)",
        "INSERT INTO remarks(account,tokens) VALUES(?1,?2)"
    };
    result = sqlite3_exec(database, "BEGIN IMMEDIATE", NULL, NULL, NULL);
    for (size_t i = 0; !result && i < G_N_ELEMENTS(sql); ++i)
        result = sqlite3_prepare_v2(database, sql[i], -1, &statements[i], NULL);
    GString *account_tokens = g_string_new(NULL);
    GString *terms = g_string_new(NULL);
    for (size_t i = 0; !result && i < json_object_array_length(rows); ++i) {
        struct json_object *row = json_object_array_get_idx(rows, i);
        const char *account = string_field(row, "welinkId");
        const char *name = string_field(row, "userName");
        const char *work = string_field(row, "workId");
        const char *remark = string_field(row, "remark");
        if (!json_object_is_type(row, json_type_object) || !account || !*account || !name || !work || !remark) {
            result = fail(SQLITE_MISUSE, "Search contact requires string welinkId, userName, workId and remark");
            break;
        }
        result = insert(statements[0], account, json_object_to_json_string_ext(row, JSON_C_TO_STRING_PLAIN), -1);
        if (!result && *name) {
            size_t length = strlen(name);
            result = pinyin_terms(name, length, terms);
            if (!result) result = insert(statements[2], account, terms->str, (int)terms->len);
            if (!result) {
                if (wide_name(name, length)) {
                    g_string_truncate(terms, 0);
                    for (const char *p = name; *p; p = g_utf8_next_char(p)) {
                        g_string_append_len(terms, p, g_utf8_next_char(p) - p);
                        g_string_append_c(terms, ' ');
                    }
                } else if (terms->len) g_string_append_c(terms, ' ');
                /* The native USERNAME stream appends, rather than replaces,
                 * the raw name. This affects term frequency and phrases. */
                g_string_append(terms, name);
                result = terms->len > INT_MAX ? SQLITE_TOOBIG :
                    insert(statements[1], account, terms->str, (int)terms->len);
            }
        }
        g_string_assign(account_tokens, account);
        g_string_append_c(account_tokens, 0);
        g_string_append(account_tokens, work);
        if (!result && account_tokens->len > INT_MAX) result = SQLITE_TOOBIG;
        if (!result) result = insert(statements[3], account, account_tokens->str, (int)account_tokens->len);
        if (!result && *remark) result = insert(statements[4], account, remark, -1);
    }
    g_string_free(account_tokens, TRUE);
    g_string_free(terms, TRUE);
    if (!result) result = sqlite3_exec(database, "COMMIT", NULL, NULL, NULL);
    if (result) {
        sqlite3_exec(database, "ROLLBACK", NULL, NULL, NULL);
        if (!failure[0]) fail(result, "Search contact transaction failed");
    }
done:
    for (size_t i = 0; i < G_N_ELEMENTS(statements); ++i) sqlite3_finalize(statements[i]);
    if (rows) json_object_put(rows);
    g_mutex_unlock(&lock);
    return result;
}

static int select_index(const char *table, const char *expression, int size, sqlite3_int64 offset)
{
    char sql[384];
    snprintf(sql, sizeof(sql), "INSERT OR IGNORE INTO matched SELECT account FROM "
        "(SELECT DISTINCT account,bm25(%s) AS score FROM %s WHERE tokens MATCH ?1 "
        "ORDER BY score DESC LIMIT ?2 OFFSET ?3)", table, table);
    sqlite3_stmt *statement = NULL;
    int result = sqlite3_prepare_v2(database, sql, -1, &statement, NULL);
    if (!result) result = sqlite3_bind_text(statement, 1, expression, -1, SQLITE_STATIC);
    if (!result) result = sqlite3_bind_int(statement, 2, size);
    if (!result) result = sqlite3_bind_int64(statement, 3, offset);
    int step = result ? result : sqlite3_step(statement);
    int expression_error = !result && step == SQLITE_ERROR;
    if (!result) result = step == SQLITE_DONE ? SQLITE_OK : step;
    /* Raw ordinary name/account expressions can be invalid FTS syntax (e.g.
     * a hyphen). Only that branch has no match; the quoted remark search still
     * runs. Do not convert storage, allocation or corruption errors to success. */
    if (expression_error) {
        const char *error = sqlite3_errmsg(database);
        if (g_str_has_prefix(error, "fts5: syntax error") || g_str_has_prefix(error, "no such column:") ||
            !strcmp(error, "unterminated string") || !strcmp(error, "unknown special query:")) result = SQLITE_OK;
    }
    sqlite3_finalize(statement);
    return result;
}

const char *query_fts_index(const char *key, int page_number, int page_size)
{
    g_mutex_lock(&lock);
    failure[0] = 0;
    g_clear_pointer(&response, g_free);
    char *trimmed = NULL;
    int result = SQLITE_OK;
    if (!database) { fail(SQLITE_MISUSE, "Search is not initialized"); goto done; }
    if (!key || !g_utf8_validate(key, -1, NULL) || strlen(key) > INT_MAX) {
        fail(SQLITE_MISUSE, "Search key must be valid UTF-8"); goto done;
    }
    trimmed = g_strdup(key);
    key = g_strstrip(trimmed);
    result = sqlite3_exec(database, "BEGIN; DELETE FROM matched", NULL, NULL, NULL);
    sqlite3_int64 offset = page_number > 1 && page_size > 0 ? (sqlite3_int64)(page_number - 1) * page_size : 0;
    GString *expression = g_string_sized_new(strlen(key) + 8);
    if (!result && *key && page_size) {
        size_t length = strlen(key);
        int account_threshold = g_ascii_isalpha(*key) ? 3 : 4;
        if (length >= (size_t)account_threshold) {
            g_string_assign(expression, key); g_string_append_c(expression, '*');
            result = select_index("accounts", expression->str, page_size, offset);
        }
        if (!result && wide_name(key, length)) {
            g_string_truncate(expression, 0);
            for (const char *p = key; *p; p = g_utf8_next_char(p)) {
                if (*p == ' ' || g_utf8_get_char(p) == 0xb7) continue;
                g_string_append_len(expression, p, g_utf8_next_char(p) - p);
                g_string_append_c(expression, ' ');
            }
            result = select_index("names", expression->str, page_size, offset);
        } else if (!result && latin_name(key, length, 0)) result = select_index("names", key, page_size, offset);
        if (!result && latin_name(key, length, 1)) result = select_index("pinyin", key, page_size, offset);
        if (!result) {
            g_string_assign(expression, "\"");
            for (const char *p = key; *p; ++p) {
                if (*p == '"') g_string_append_c(expression, '"');
                g_string_append_c(expression, *p);
            }
            g_string_append(expression, "\"*");
            result = select_index("remarks", expression->str, page_size, offset);
        }
    }
    g_string_free(expression, TRUE);
    sqlite3_stmt *statement = NULL;
    if (!result) result = sqlite3_prepare_v2(database,
        "SELECT record FROM contacts WHERE account IN (SELECT account FROM matched) ORDER BY sequence LIMIT ?1",
        -1, &statement, NULL);
    if (!result) result = sqlite3_bind_int(statement, 1, page_size);
    GString *json = g_string_new("[");
    if (!result) {
        int step;
        while ((step = sqlite3_step(statement)) == SQLITE_ROW) {
            if (json->len != 1) g_string_append_c(json, ',');
            const char *record = (const char *)sqlite3_column_text(statement, 0);
            if (!record) { result = SQLITE_NOMEM; break; }
            g_string_append_len(json, record, sqlite3_column_bytes(statement, 0));
        }
        if (!result && step != SQLITE_DONE) result = step;
    }
    sqlite3_finalize(statement);
    if (!result) result = sqlite3_exec(database, "COMMIT", NULL, NULL, NULL);
    if (result) sqlite3_exec(database, "ROLLBACK", NULL, NULL, NULL);
    if (!result) { g_string_append_c(json, ']'); response = g_string_free(json, FALSE); }
    else { g_string_free(json, TRUE); fail(result, "Search query failed"); }
done:
    g_free(trimmed);
    g_mutex_unlock(&lock);
    return response;
}
