// Linked into the server's programs when they are built for the thread checker.
//
// The installed gRPC was built without that checker. So the checker does not see how gRPC hands a
// call from one of its threads to the next, and takes every such step for a race. These lines leave
// out what gRPC's own code touches, and the code generated for our messages. "top" means only the
// very function that touches the memory, so what our own functions do is still watched.
extern "C" const char* __tsan_default_suppressions();
extern "C" const char* __tsan_default_options();

const char* __tsan_default_suppressions() {
  return "race_top:^grpc::\n"
         "race_top:^std::*<grpc::\n"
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
  return "halt_on_error=1";
#endif
}
