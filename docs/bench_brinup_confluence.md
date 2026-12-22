# CMS Bench Bring\-up Guide

> **Work in progress:** This document describes the current procedure for building a new Current Measurement System (CMS) Bench. Some of these steps should eventually be automated.

---

# Hardware Requirements

A complete CMS Bench consists of:

- Raspberry Pi 4 or Raspberry Pi 5
- 2 × Wireless Pro Kits (WPKs)
- 2 × Radio Boards
- 1 × Joulescope JS220
- 1 × microSD card
- 1 × Ethernet connection

Both of the WPKs and the Joulescope must be connected to the USB ports of the RPi5 from the start, this allows to bring-up the system step by step to check the correct functioning.

---

# Operating System Installation

The bench uses **Raspberry Pi OS Lite** to keep the installation lightweight and suitable for headless operation, version tested is raspi-os-trixie-2024-04-21.

Unfortunately, due to corporate network restrictions, the Raspberry Pi Imager customization options may fail to configure the initial user account and networking.

If this happens:

- Connect a monitor and keyboard to the RPi5 for the initial boot, this will show a menu where the user creation will me managed.
- Complete the first-boot user creation manually, using the default \`admin\` user is the current procedure. On the headless RaspiOS installations an interface based on *ncurses* just like Linux kernel *menuconfig* will guide the user through this step.
- This process should eventually be automated, since requiring physical access defeats the purpose of a remotely managed bench.

Some tools used in the CMS Benches are ran as an ELF file compiled to use 4KB page size, but the default kernel usage on a RPi5 is 16KB page size. This is easily fixed by editing the  config.txt file and adding the following at the end.


```
sudo nano /boot/firmware/config.txt
...
[all]
kernel=kernel8.img
```

It is required to reboot the RPi5 for these changes to take effect.

A final step to prevent unexpected and undesired behavior on the CMS Bench must be to disable the hibernation and suspension of the system after long idle times, in order to do this we configure with the following command:

```
sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target
```


---

# Fixing Time Before Package Installation

Network restrictions prevent the Raspberry Pi from synchronizing time during the initial setup. Since `apt` refuses to update with an incorrect system time, manually set the current date first:


```
sudo date -s "YYYY-MM-DD HH:MM:SS"
sudo apt update
```



After networking is functioning correctly, NTP should synchronize the clock automatically.

---

# Enable SSH

In order to interact with a CMS Bench it must be connected to the company's laboratory network,this might need IT's help on this step. Once the system is reachable on the network, enable SSH so the monitor and keyboard are no longer required.

```
sudo systemctl enable ssh
sudo systemctl start ssh
hostname -I 
```

`The reported IP address can now be used for remote access.`

---

# Configure the Hostname

The IP addresses on the internal network are assigned using the DHCP service, which will probably assign a different IP address to the same CMS Bench after the next boot cycle. Giving each bench a unique hostname will avoid such unplesantries and will make sure the bench is available through a name or a particular string.

Example:

`cms-bench-001 cms-bench-002 cms-bench-003`

Avoid generic hostnames that make identifying the correct bench difficult and confirm the availability of the bench number beforehand. At this stage the CMS Tool the agreement is that the number of CMS Benches is not going to be greater than 50 around the company, for such low numbers adding capacity to the CMS protocol to detect and enumerate the benches automatically is unnecessary trade-off. Keeping the hostnames in a Confluence is a reasonable, yet prone to error, method to hold the CMS Tool bookkeeping of the available CSM Benches.

The hostname can be changed with:

```
sudo hostnamectl set-hostname cms-bench-<AVAILABLE_BENCH_NUMBER>
```


---

# Configuring Simplicity Commander

To install a version of **Simplicity Commander** that is known to work correctly on the RPi5 a different kernel must be chosen to use. A known issue on RPi5 is that `aarch64` application compiled for 16KB memory pages do not run on the default RPi5 kernel, that is configured to use 4KB memory paging. The kernel image comes installed by default on any fresh installation of RPiOS on any RPi5. The only requirement is to change the system to use that kernel instead.

Before doing any changes first check the page size of the system with the `getconf PAGESIZE` which should be `4096`.

The CMS Benches are currently being tested with [Simplicity Commander 1v21p1b1949. ](https://artifactory.silabs.net/artifactory/hwtools-releases/Software/Simplicity-Commander/1v21p1/Commander-cli_linux_aarch64_1v21p1b1949.tar.bz)

> **Note**
> 
> At the time of writing, the latest Commander release has page fault issues on the Raspberry Pi 5. Use the validated version documented by the project until this issue is resolved.

To ensure the correct functioning of Simplicity Commander on the CMS Benches, one must copy the udev rules on the provided directory for "commander-cli" called 99-jlink.rules:

```
sudo cp tools/commander-cli/99-jlink.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules
sudo udevadm trigger
sudo usermod -a -G plugdev admin
```





---

# Install Joulescope udev Rules

Download the official Joulescope udev rules:

```
sudo wget -O /etc/udev/rules.d/99-joulescope.rules https://raw.githubusercontent.com/jetperch/pyjoulescope/master/99-joulescope.rules
 
```


`Unfortunately, the supplied rules require one modification on newer Raspberry Pi OS versions.`

In the file ***99-joulescope-rules*** Locate the following line:

`ACTION!="add", SUBSYSTEM!="usb_device", GOTO="jlink_rules_end"`

Replace it with:

`ACTION!="add", SUBSYSTEM!="usb", GOTO="jlink_rules_end"`

Without this modification the rules will not trigger correctly on current kernels.

---

# Reload udev Rules

Reload the modified rules:

```
sudo udevadm control --reload-rules
sudo udevadm trigger
sudo usermod -a -G plugdev admin 
```

Reconnect the Joulescope afterwards.

Without reconnecting the device, the permissions will not be applied correctly.

---

# Configure ***usbreset ***Access

The CMS software performs a **USB reset** on the Joulescope after each test. This is intentional. After long periods of continuous execution, the JS220 USB driver can become unresponsive. Resetting the USB device prevents the driver from hanging and avoids requiring a complete Raspberry Pi reboot. Please be advised that this command is not accessible without *sudo.*

```
 sudo usbreset
```

* *

`Remember to start the CMS Deamon with user priviledges, this will allow a smooth testing and avoid the system asking for permissions when calling usbreset.`

> **TODO**
> 
> This configuration should be performed automatically during bench provisioning.

---

# Serial Port Configuration

**Never** use:

`/dev/ttyACM0 /dev/ttyACM1 ...`

These device names depend on enumeration order and may change after every reboot.

Instead, always access the debuggers using the persistent device paths provided by udev:

`/dev/serial/by-id/usb-Silicon_Labs_J-Link_Pro_OB_<JLINK_SERIAL>-if00`

Example:

`/dev/serial/by-id/usb-Silicon_Labs_J-Link_Pro_OB_440365029-if00`

This guarantees that the DUT and Tester always map to the intended hardware regardless of USB enumeration order.

This is especially important for remotely managed benches where physically identifying devices is impractical. Please read the the JLink serial numbers on the WPK LCD display and confirm the J-Link connection using "commander -v" on the terminal, this way you ensure that the DUT and the Tester are properly identified, the DUT is on BAT more and the Tester is on AEM mode.

---

# Recommended Bench Layout

The intended CMS Bench architecture contains one of the following:

- Raspberry Pi
- Joulescope JS220
- DUT WPK
- Tester WPK
- Ethernet
- Stable power supply

Labeling the CMS Bench with the corresponding hostname should simplify remote debugging and maintenance. This document considers unnecessary to add the cabling in the listing.  
  
The Joulescope Logic Analyzer also needs to be connected to an specific order, this could vary from time to time depending on different IC PRS capabilities and pinout. For BRD4182A, the the wiring is shown in the figure below. The Yellow cable is IN0 and represents the TX\_Transmiting signal, the Red cable is IN1 and represents the RX\_Transmiting signal, finally, the Brown cable is OUT0 that represents the WakeLock Signal. If any of these cables are not connected the CMS Bench will be unable to take correct measurements (due to IN0 and IN1) and will not be able to get the DUT from deep sleep (due to the WakeLock pin mismatch).  
  

---

# Future Automation

The following tasks should eventually be automated:

- Raspberry Pi OS customization
- Initial user creation
- SSH enablement
- Hostname configuration
- Commander installation
- Joulescope installation
- udev rule installation
- usbreset permissions
- Docker installation
- Container deployment
- Bench configuration
- Local configuration generation
- Device discovery
- Health verification

The goal is for a freshly imaged Raspberry Pi to become a fully operational CMS Bench with minimal manual intervention.
