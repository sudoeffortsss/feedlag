// Linked into the server's programs when they are built for the thread checker.
//
// The installed gRPC was built without that checker. So the checker does not see how gRPC hands a
// call from one of its threads to the next, and takes every such step for a race. These lines leave
// out what gRPC's own code touches, and the code generated for our messages. "top" means only the
// very function that touches the memory, so two of our own functions are still watched against each
// other. One of ours against one of theirs is not, because one side that matches is enough. So
// nothing here notices if we touch a message that gRPC still has in its hands.
extern "C" const char* __tsan_default_suppressions();
extern "C" const char* __tsan_default_options();

const char* __tsan_default_suppressions() {
  return "race_top:^grpc::\n"
         "race_top:^std::*<grpc::\n"
         "race_top:^std::*<void (bool)\n"  // gRPC's callbacks, as they are called on Linux
         "race_top:google::protobuf::\n"
         "race_top:^feedlag::scheduler::v1::\n";
}

// The end-to-end tests do not read what the scheduler prints. They do notice when it is gone.
//
// To see that one of the lines above applies, the checker needs the name of the function. On a Mac
// it asks another program for it, atos, and the scheduler stands still until that has answered.
// That took up to six seconds. An empty path means: look it up in here. That gives no line numbers,
// which TSAN_OPTIONS=external_symbolizer_path=/usr/bin/atos brings back when there is something to
// find.
const char* __tsan_default_options() {
#ifdef __APPLE__
  return "halt_on_error=1 external_symbolizer_path=''";
#else
  // On a Mac the checker does the first of these by itself. gRPC takes memory on one thread and
  // frees it on another, under locks that the checker cannot see. The second one makes it say the
  // name of the whole function, which is what the lines above are written for, and not the name of
  // a smaller one that was built into it.
  return "halt_on_error=1 ignore_interceptors_accesses=1 symbolize_inline_frames=0";
#endif
}
