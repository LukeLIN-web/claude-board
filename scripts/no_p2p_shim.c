/* Built and preloaded by gpu_wait.py into every job that runs on more than one card: the CUDA runtime is told that no
 * card can reach another directly, so copies between cards go through host memory. Enabling peer access "succeeds"
 * without doing anything, for callers that enable it without asking first. */
int cudaDeviceCanAccessPeer(int *canAccessPeer, int device, int peerDevice) {
    (void)device; (void)peerDevice;
    if (canAccessPeer) *canAccessPeer = 0;
    return 0;
}
int cudaDeviceEnablePeerAccess(int peerDevice, unsigned int flags) {
    (void)peerDevice; (void)flags;
    return 0;
}
