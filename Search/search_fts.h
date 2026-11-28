#ifndef WELINK_SEARCH_FTS_H
#define WELINK_SEARCH_FTS_H

/* Zero means the requested initialization/transaction actually succeeded.
 * Query returns borrowed UTF-8 JSON until the next query on this thread, or NULL
 * on failure. The error string never contains contact or query contents. */
#define SEARCH_EXPORT __attribute__((visibility("default")))
SEARCH_EXPORT int init_fts(const char *configuration_json);
SEARCH_EXPORT int build_fts_index(const char *contact_array_json);
SEARCH_EXPORT const char *query_fts_index(const char *key, int page_number, int page_size);
SEARCH_EXPORT const char *search_fts_error(void);
SEARCH_EXPORT void search_fts_shutdown(void);

#endif
